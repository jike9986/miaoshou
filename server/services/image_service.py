from __future__ import annotations
import asyncio
import base64
import binascii
import logging
import os
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
import httpx
from sqlalchemy import func
from sqlalchemy.orm import Session
from core import errors
from core.config import get_settings
from core.constants import (
    IMAGE_BUDGET_MILLIYUAN,
    IMAGE_MAX_BYTES,
    IMAGE_MODEL,
    IMAGE_RATE_LIMITS,
    IMAGE_SIZES,
    UNIT_MILLIYUAN,
)
from core.utils import image_job_id, now_ts, redact, safe_filename, sha256_hex
from models.image_job import ImageJob
from models.product import Product
from services import setting_service
from services.miaoshou import system_proxy
TRANSLATION_PROMPT_TEMPLATE = (
    "任务：仅把原商品图片中的全部中文翻译成{language}，逐处替换中文文字。"
    "准确、完整地翻译标题、卖点、说明、小字和水印，不遗漏、不编造。"
    "保留已有非中文文字、数字、型号、尺寸、单位、商标及图标。"
    "保持文字原有的位置、层级、字体风格、颜色、对齐和间距；译文过长时仅在原文字区域内缩小或换行。"
    "只修复清除中文字后的局部背景；商品外观、颜色、材质、光影、背景、构图和画面比例保持原样。"
    "输出前逐处核对：所有中文均已替换为{language}，没有汉字或中文残影；只输出编辑后的图片。"
)
LANGUAGE_PROMPT_NAMES = {
    "ms": "马来语",
    "en": "英语",
    "th": "泰语",
    "vi": "越南语",
    "id": "印尼语",
}
TRANSLATION_PROMPT = TRANSLATION_PROMPT_TEMPLATE.format(language="马来语")
def translation_prompt(language: str = "ms") -> str:
    target = str(language or "ms").strip().lower()
    name = LANGUAGE_PROMPT_NAMES.get(target, "马来语")
    return TRANSLATION_PROMPT_TEMPLATE.format(language=name)
WINDOWS = {"minute": 60, "hour": 3600, "day": 86400}
IMAGE_CONCURRENCY = 24
UPSTREAM_IMAGE_CONCURRENCY = 500
PER_USER_IMAGE_CONCURRENCY = 50
TEACHER_WRITEBACK_CONCURRENCY = 5
MEMBER_WRITEBACK_CONCURRENCY = 1
_GLOBAL_SUBMIT_SLOTS = threading.BoundedSemaphore(UPSTREAM_IMAGE_CONCURRENCY)
_USER_SUBMIT_SLOTS: dict[int, threading.BoundedSemaphore] = {}
_USER_SUBMIT_LOCK = threading.Lock()
def _user_submit_slot(operator_id: int | None) -> threading.BoundedSemaphore | None:
    if operator_id is None:
        return None
    if _operator_is_privileged(operator_id):
        return None
    with _USER_SUBMIT_LOCK:
        slot = _USER_SUBMIT_SLOTS.get(operator_id)
        if slot is None:
            slot = threading.BoundedSemaphore(PER_USER_IMAGE_CONCURRENCY)
            _USER_SUBMIT_SLOTS[operator_id] = slot
        return slot
def _operator_is_privileged(operator_id: int) -> bool:
    cached = _PRIVILEGED_CACHE.get(operator_id)
    if cached is not None:
        return cached
    try:
        from db.session import SessionLocal
        from models import Operator
        from services import operator_service
        db = SessionLocal()
        try:
            operator = db.query(Operator).filter(Operator.id == operator_id).one_or_none()
            privileged = (operator is not None
                          and operator_service.role_of(operator) in {
                              operator_service.ROLE_ADMIN,
                              operator_service.ROLE_TEACHER})
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - 判定失败按受限处理
        privileged = False
    _PRIVILEGED_CACHE[operator_id] = privileged
    return privileged
_PRIVILEGED_CACHE: dict[int, bool] = {}
def writeback_concurrency(operator_id: int | None) -> int:
    if operator_id is not None and _operator_is_privileged(operator_id):
        return TEACHER_WRITEBACK_CONCURRENCY
    return MEMBER_WRITEBACK_CONCURRENCY
STATUSES = ("queued", "submitted", "ready", "unknown", "failed")
def rate_limits(db: Session) -> dict[str, int]:
    configured = setting_service.image_limits(db)
    limits = dict(IMAGE_RATE_LIMITS)
    for key in ("minute", "hour", "day"):
        try:
            value = int(configured.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            limits[key] = value
    return limits
def budget_limit(db: Session) -> int:
    configured = setting_service.image_limits(db)
    try:
        value = int(configured.get("budgetMilliyuan"))
    except (TypeError, ValueError):
        return IMAGE_BUDGET_MILLIYUAN
    return value if value > 0 else IMAGE_BUDGET_MILLIYUAN
def reserved_total(db: Session, *, operator_id: int | None = None) -> int:
    query = (db.query(func.coalesce(func.sum(ImageJob.reserved_milliyuan), 0))
             .filter(ImageJob.status.in_(("queued", "submitted", "unknown"))))
    if operator_id is not None:
        query = query.filter(ImageJob.operator_id == operator_id)
    total = query.scalar()
    return int(total or 0)
def usage(db: Session, *, operator_id: int | None = None) -> dict[str, Any]:
    now = time.time()
    limits = rate_limits(db)
    used: dict[str, int] = {}
    for name, window in WINDOWS.items():
        query = db.query(ImageJob).filter(ImageJob.created_at >= now - window)
        if operator_id is not None:
            query = query.filter(ImageJob.operator_id == operator_id)
        used[name] = query.count()
    next_slot = 0.0
    for name, window in WINDOWS.items():
        if used[name] >= limits[name]:
            query = db.query(ImageJob.created_at).filter(
                ImageJob.created_at >= now - window)
            if operator_id is not None:
                query = query.filter(ImageJob.operator_id == operator_id)
            oldest = (query.order_by(ImageJob.created_at.asc())
                      .offset(max(0, used[name] - limits[name])).first())
            if oldest and oldest[0]:
                next_slot = max(next_slot, float(oldest[0]) + window - now)
    reserved = reserved_total(db, operator_id=operator_id)
    limit = budget_limit(db)
    return {
        "usedToday": used["day"],
        "usedThisHour": used["hour"],
        "usedThisMinute": used["minute"],
        "budgets": limits,
        "nextSlotSeconds": round(max(0.0, next_slot), 1),
        "budget": {
            "limitMilliyuan": limit,
            "reservedMilliyuan": reserved,
            "remainingMilliyuan": max(0, limit - reserved),
            "unitMilliyuan": UNIT_MILLIYUAN,
        },
    }
RATE_WAIT_SECONDS = 300
RATE_WAIT_STEP = 5.0
def _reserve_slot(db: Session) -> None:
    import time as _time
    deadline = _time.monotonic() + RATE_WAIT_SECONDS
    while True:
        state = usage(db)
        used = {
            "minute": state["usedThisMinute"],
            "hour": state["usedThisHour"],
            "day": state["usedToday"],
        }
        blocking = [name for name in WINDOWS if used[name] >= state["budgets"][name]]
        if not blocking:
            return
        if "day" in blocking:
            raise errors.AppError(
                "RATE_LIMITED",
                f"图片翻译今日额度已用完（每天 {state['budgets']['day']} 张），"
                "请在图片设置里调整额度或明天再试",
                status=429,
                details={"budgets": state["budgets"], "blocked": blocking},
            )
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            raise errors.AppError(
                "RATE_LIMITED",
                f"图片翻译排队超过 {RATE_WAIT_SECONDS} 秒仍未轮到："
                f"每分钟最多 {state['budgets']['minute']} 张、"
                f"每小时 {state['budgets']['hour']} 张",
                status=429,
                details={"budgets": state["budgets"], "blocked": blocking,
                         "waitedSeconds": RATE_WAIT_SECONDS},
            )
        _time.sleep(min(RATE_WAIT_STEP, remaining))
        db.expire_all()
async def _reserve_slot_async(db: Session) -> None:
    import time as _time
    deadline = _time.monotonic() + RATE_WAIT_SECONDS
    while True:
        state = usage(db)
        used = {
            "minute": state["usedThisMinute"],
            "hour": state["usedThisHour"],
            "day": state["usedToday"],
        }
        blocking = [name for name in WINDOWS if used[name] >= state["budgets"][name]]
        if not blocking:
            return
        if "day" in blocking:
            raise errors.AppError(
                "RATE_LIMITED",
                f"图片翻译今日额度已用完（每天 {state['budgets']['day']} 张），"
                "请在图片设置里调整额度或明天再试",
                status=429,
                details={"budgets": state["budgets"], "blocked": blocking},
            )
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            raise errors.AppError(
                "RATE_LIMITED",
                f"图片翻译排队超过 {RATE_WAIT_SECONDS} 秒仍未轮到："
                f"每分钟最多 {state['budgets']['minute']} 张、"
                f"每小时 {state['budgets']['hour']} 张",
                status=429,
                details={"budgets": state["budgets"], "blocked": blocking,
                         "waitedSeconds": RATE_WAIT_SECONDS},
            )
        await asyncio.sleep(min(RATE_WAIT_STEP, remaining))
        db.expire_all()
def _client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(240.0, connect=15.0),
                        follow_redirects=False, proxy=system_proxy())
def _api_key() -> str:
    key = get_settings().image_api_key()
    if not key:
        raise errors.AppError(
            "IMAGE_KEY_MISSING",
            "图片翻译服务未配置密钥：请设置 AOHUANG_IMAGE_KEY 或写入数据目录的 image-key.txt",
            status=503,
        )
    return key
SHRINK_LIMIT = 500 * 1024
SHRINK_MAX_SIDE = 1200
SHRINK_QUALITY = 85
RESULT_JPEG_QUALITY = 95
RESULT_KEEP_AS_IS_BYTES = 300 * 1024
def _shrink(raw: bytes) -> bytes:
    if len(raw) <= SHRINK_LIMIT:
        return raw
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as image:
            if max(image.size) <= SHRINK_MAX_SIDE:
                return raw
            has_alpha = image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info)
            if has_alpha:
                if image.mode != "RGBA":
                    image = image.convert("RGBA")
                background = Image.new("RGB", image.size, (255, 255, 255))
                background.paste(image, mask=image.split()[3])
                image = background
            else:
                image = image.convert("RGB")
            image.thumbnail((SHRINK_MAX_SIDE, SHRINK_MAX_SIDE), Image.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=SHRINK_QUALITY, optimize=True)
        smaller = buffer.getvalue()
        return smaller if len(smaller) < len(raw) else raw
    except (ImportError, OSError, ValueError):
        return raw
def _repair_zone_url(url: str) -> str:
    text = str(url or "").strip()
    if not text.startswith("https://"):
        return url
    try:
        from services import image_upload
    except Exception:  # noqa: BLE001 - 循环依赖兜底
        return url
    product_dir, product_base, _pl, _pb = image_upload._zone_paths("product")
    auto_dir, auto_base, _al, _ab = image_upload._zone_paths("auto")
    if text.startswith(product_base):
        name = text[len(product_base):]
        if not name or "/" in name:
            return url
        if os.path.isfile(os.path.join(product_dir, name)):
            return url
        if os.path.isfile(os.path.join(auto_dir, name)):
            return auto_base + name
        return url
    if text.startswith(auto_base):
        name = text[len(auto_base):]
        if not name or "/" in name:
            return url
        if os.path.isfile(os.path.join(auto_dir, name)):
            return url
        if os.path.isfile(os.path.join(product_dir, name)):
            return product_base + name
        return url
    return url
def _fetch_source(url: str) -> bytes:
    if url.startswith("data:"):
        return _decode_base64(url.split(",", 1)[-1])
    url = _repair_zone_url(url)
    try:
        with httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0),
                          follow_redirects=True, proxy=system_proxy()) as client:
            response = client.get(url)
    except httpx.HTTPError as exc:
        raise errors.upstream(f"下载原图失败：{type(exc).__name__}") from None
    if response.status_code >= 400:
        raise errors.upstream(f"下载原图失败：HTTP {response.status_code}")
    raw = response.content
    if len(raw) > IMAGE_MAX_BYTES:
        raise errors.AppError(errors.IMAGE_TOO_LARGE,
                              f"原图超过 {IMAGE_MAX_BYTES // (1024 * 1024)} MB",
                              status=400, details={"url": url, "bytes": len(raw)})
    if not raw:
        raise errors.upstream("下载原图得到空内容")
    return raw
def _decode_base64(value: str) -> bytes:
    try:
        raw = base64.b64decode(value, validate=False)
    except (binascii.Error, ValueError):
        raise errors.validation("imageBase64 不是合法 base64", field="imageBase64") from None
    if len(raw) > IMAGE_MAX_BYTES:
        raise errors.AppError(errors.IMAGE_TOO_LARGE,
                              f"原图超过 {IMAGE_MAX_BYTES // (1024 * 1024)} MB",
                              status=400, details={"bytes": len(raw)})
    return raw
def _image_type(raw: bytes) -> tuple[str, str] | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    return None
def _gif_to_jpeg(raw: bytes) -> bytes:
    if raw[:6] not in (b"GIF87a", b"GIF89a"):
        return raw
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as image:
            image.seek(0)
            frame = image.convert("RGB")
            if max(frame.size) > SHRINK_MAX_SIDE:
                frame.thumbnail((SHRINK_MAX_SIDE, SHRINK_MAX_SIDE), Image.LANCZOS)
            buffer = io.BytesIO()
            frame.save(buffer, format="JPEG", quality=SHRINK_QUALITY, optimize=True)
        converted = buffer.getvalue()
        return converted or raw
    except (ImportError, OSError, ValueError):
        return raw
def _first_text(value: Any, names: set[str]) -> str:
    found = ""
    def visit(node: Any) -> None:
        nonlocal found
        if found:
            return
        if isinstance(node, Mapping):
            for key, item in node.items():
                if str(key).lower() in names and isinstance(item, (str, int)) and str(item).strip():
                    found = str(item).strip()
                    return
                visit(item)
        elif isinstance(node, list):
            for item in node:
                visit(item)
    visit(value)
    return found
def _image_urls(data: Any) -> list[str]:
    urls: list[str] = []
    def visit(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, item in node.items():
                lowered = str(key).lower()
                if lowered in {"url", "image_url", "imageurl", "result_url", "resulturl",
                               "output_url", "outputurl", "b64_json"} and isinstance(item, str):
                    if item and item not in urls:
                        urls.append(item)
                    continue
                visit(item)
        elif isinstance(node, list):
            for item in node:
                visit(item)
        elif (isinstance(node, str)
                and node.startswith(("https://", "http://", "data:image"))
                and node not in urls):
            urls.append(node)
    visit(data)
    return urls
def _decode_result(data: Mapping[str, Any]) -> bytes | None:
    for item in data.get("data") or [] if isinstance(data.get("data"), list) else []:
        if isinstance(item, Mapping) and item.get("b64_json"):
            try:
                return base64.b64decode(str(item["b64_json"]))
            except (binascii.Error, ValueError):
                continue
    for url in _image_urls(data):
        if url.startswith("data:"):
            try:
                return base64.b64decode(url.split(",", 1)[-1])
            except (binascii.Error, ValueError):
                continue
        try:
            with httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0),
                              follow_redirects=True, proxy=system_proxy()) as client:
                response = client.get(url)
            if response.status_code < 400 and response.content:
                return response.content
        except httpx.HTTPError:
            continue
    return None
def _submit(raw: bytes, size: str, *, prompt: str) -> dict[str, Any]:
    settings = get_settings()
    key = _api_key()
    raw = _gif_to_jpeg(raw)
    detected = _image_type(raw)
    if detected is None:
        raise errors.unprocessable("图片格式须为 PNG、JPEG 或 WebP")
    mime, extension = detected
    fields = {
        "model": IMAGE_MODEL,
        "prompt": prompt,
        "n": "1",
        "size": size,
        "quality": "high",
        "response_format": "b64_json",
    }
    try:
        with _client() as client:
            response = client.post(settings.edits_endpoint(), data=fields,
                                   files={"image": (f"source.{extension}", raw, mime)},
                                   headers={"Authorization": f"Bearer {key}"})
    except httpx.TimeoutException:
        raise errors.AppError(errors.UPSTREAM_UNKNOWN_RESULT,
                              "图片请求超时，结果未确认（可能已扣费），不会自动重试",
                              status=502) from None
    except httpx.HTTPError as exc:
        raise errors.AppError(errors.UPSTREAM_UNKNOWN_RESULT,
                              f"图片请求结果未知（{type(exc).__name__}），未自动重试",
                              status=502) from None
    try:
        data = response.json()
    except ValueError:
        data = {}
    task_id = _first_text(data, {"task_id", "taskid", "job_id", "jobid"})
    if not task_id:
        for header in ("x-task-id", "x-taskid", "x-job-id"):
            value = str(response.headers.get(header) or "").strip()
            if value:
                task_id = value
                break
    upstream_status = _first_text(data, {"status", "state", "task_status"})
    if response.status_code >= 400:
        message = _first_text(data, {"message", "error", "msg"}) or f"HTTP {response.status_code}"
        safe = redact(message, [key, f"Bearer {key}"])[:200]
        raise errors.upstream(f"图片服务返回失败：{safe}",
                              status=response.status_code)
    output = _decode_result(data) if isinstance(data, Mapping) else None
    if output:
        return {"image": output, "taskId": task_id, "status": "ready"}
    if task_id:
        return {"image": None, "taskId": task_id, "status": "submitted",
                "upstreamStatus": upstream_status or "processing"}
    raise errors.AppError(errors.UPSTREAM_UNKNOWN_RESULT,
                          "图片服务返回成功但没有图片也没有任务 ID；结果未确认，不会自动重试",
                          status=502)
def query_task(task_id: str) -> dict[str, Any]:
    settings = get_settings()
    key = _api_key()
    endpoint = f"{settings.task_endpoint().rstrip('/')}/{task_id}"
    try:
        with httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0),
                          proxy=system_proxy()) as client:
            response = client.get(endpoint, headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as exc:
        raise errors.upstream(f"查询图片任务失败：{type(exc).__name__}") from None
    if response.status_code == 404:
        return {"status": "submitted", "upstreamStatus": "not_found",
                "message": "上游暂时查不到这个任务，稍后重试"}
    if response.status_code >= 400:
        raise errors.upstream(f"查询图片任务失败：HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError:
        data = {}
    status = (_first_text(data, {"status", "state", "task_status"}) or "").lower()
    output = _decode_result(data) if isinstance(data, Mapping) else None
    if output:
        return {"status": "ready", "image": output, "upstreamStatus": status or "succeeded"}
    if status in {"failed", "error", "cancelled", "canceled"}:
        return {"status": "failed", "upstreamStatus": status,
                "message": _first_text(data, {"message", "error", "msg"}) or "上游任务失败"}
    return {"status": "submitted", "upstreamStatus": status or "processing"}
def serialize(job: ImageJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "batchId": job.batch_id or "",
        "productId": str(job.product_id) if job.product_id else None,
        "detailId": job.detail_id or "",
        "source": job.source,
        "sourceUrl": job.source_url or "",
        "status": job.status,
        "model": job.model,
        "prompt": job.prompt,
        "size": job.size,
        "reservedMilliyuan": int(job.reserved_milliyuan or 0),
        "taskId": job.task_id,
        "upstreamStatus": job.upstream_status or "",
        "filename": job.filename or None,
        "previewUrl": (f"/api/v1/images/jobs/{job.id}/file" if job.filename else None),
        "publicUrl": job.public_url or None,
        "uploadedAt": job.uploaded_at,
        "uploadError": job.upload_error or "",
        "message": job.message or "",
        "retryOf": job.retry_of,
        "attempt": int(job.attempt or 0),
        "createdAt": job.created_at,
        "updatedAt": job.updated_at,
        "readyAt": job.ready_at,
    }
def get_job(db: Session, job_id: str) -> ImageJob:
    row = db.query(ImageJob).filter(ImageJob.id == str(job_id)).one_or_none()
    if row is None:
        raise errors.not_found(f"图片任务 {job_id} 不存在", id=str(job_id))
    return row
def list_jobs(db: Session, *, batch_id: str | None = None, product_id: Any = None,
              status: str | None = None, page: int = 1, page_size: int = 50,
              operator_id: int | None = None
              ) -> dict[str, Any]:
    if status is not None and status not in STATUSES:
        raise errors.validation("任务状态无效", field="status", value=status)
    if page < 1:
        raise errors.validation("页码必须不小于 1", field="page", value=page)
    if not 1 <= page_size <= 100:
        raise errors.validation("每页数量必须在 1 到 100 之间", field="pageSize", value=page_size)
    query = db.query(ImageJob)
    if operator_id is not None:
        query = query.filter(ImageJob.operator_id == operator_id)
    if batch_id:
        query = query.filter(ImageJob.batch_id == str(batch_id))
    if product_id not in (None, ""):
        text = str(product_id)
        if text.isdigit():
            query = query.filter(ImageJob.product_id == int(text))
    if status:
        query = query.filter(ImageJob.status == status)
    total = query.count()
    rows = (query.order_by(ImageJob.created_at.desc())
            .offset((page - 1) * page_size).limit(page_size).all())
    return {
        "items": [serialize(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
        "hasMore": page * page_size < total,
        "budget": usage(db, operator_id=operator_id)["budget"],
    }
def _product_id(db: Session, value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    if not text.isdigit():
        raise errors.validation("productId 必须是数字", field="productId", value=value)
    row = db.query(Product).filter(Product.id == int(text)).one_or_none()
    if row is None:
        raise errors.not_found(f"仓库里没有商品 {text}", productId=text)
    return row.id
def _shrink_result(raw: bytes) -> tuple[bytes, str]:
    try:
        import io
        from PIL import Image
        detected = _image_type(raw)
        if detected is None:
            return raw, "jpg"
        mime, extension = detected
        if mime == "image/jpeg" and len(raw) <= RESULT_KEEP_AS_IS_BYTES:
            return raw, extension
        with Image.open(io.BytesIO(raw)) as image:
            has_alpha = image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info)
            if has_alpha:
                if image.mode != "RGBA":
                    image = image.convert("RGBA")
                background = Image.new("RGB", image.size, (255, 255, 255))
                background.paste(image, mask=image.split()[3])
                image = background
            else:
                image = image.convert("RGB")
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=RESULT_JPEG_QUALITY,
                       optimize=True, subsampling=0)
        smaller = buffer.getvalue()
        if len(smaller) < len(raw):
            return smaller, "jpg"
        return raw, extension
    except Exception:  # noqa: BLE001 - 优化失败绝不能把翻译成果弄丢
        logging.getLogger(__name__).warning(
            "翻译结果转 JPEG 失败，按原格式保存", exc_info=True)
        detected = _image_type(raw)
        return raw, (detected[1] if detected else "jpg")
def _spill_to_temp(raw: bytes) -> Path:
    settings = get_settings()
    settings.ensure_dirs()
    fd, name = tempfile.mkstemp(prefix="img-src-", suffix=".bin",
                                dir=str(settings.image_results_dir))
    with os.fdopen(fd, "wb") as fh:
        fh.write(raw)
    return Path(name)
def _read_spilled(path: Any) -> bytes:
    return Path(path).read_bytes()
def _drop_spilled(path: Any) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass
def _write_result(raw: bytes, job_id: str) -> str:
    settings = get_settings()
    settings.ensure_dirs()
    raw, extension = _shrink_result(raw)
    if _image_type(raw) is None:
        raise errors.upstream("图片服务返回的不是有效图片")
    name = f"{safe_filename(job_id)}.{extension}"
    target: Path = settings.image_results_dir / name
    target.write_bytes(raw)
    return name
def _chinese_residue(filename: str) -> str:
    if not filename:
        return ""
    try:
        from services import image_review_service
    except Exception:  # noqa: BLE001 - 缺失 OCR 模块不该影响翻译主流程
        return ""
    target = get_settings().image_results_dir / filename
    try:
        result = image_review_service.check_local_file(target)
    except Exception as exc:  # noqa: BLE001 - OCR 失败只记日志
        _log_ocr_failure(exc)
        return ""
    if result.get("error"):
        return ""
    if result.get("hasChinese") is True:
        sample = str(result.get("chineseText") or "").strip()
        hint = f"：{sample[:40]}" if sample else ""
        return f"翻译完成，但本地 OCR 仍检出中文{hint}，发海外前请复核"
    return ""
def _log_ocr_failure(exc: BaseException) -> None:
    logging.getLogger(__name__).warning(
        "译文中文残留复查失败 type=%s：%s", type(exc).__name__, exc)
def _upload_result(db: Session, job: ImageJob) -> bool:
    if (job.public_url or "").strip():
        return True
    if not job.filename:
        job.upload_error = "任务没有结果文件"
        return False
    target = get_settings().image_results_dir / job.filename
    if not target.is_file():
        job.upload_error = "结果文件不存在"
        return False
    try:
        from services import image_upload
        url = image_upload.upload_image(target)
    except Exception as exc:  # noqa: BLE001 - 上传失败只降级，绝不能掀翻翻译主流程
        job.upload_error = str(exc)[:500] or type(exc).__name__
        logging.getLogger(__name__).warning(
            "译文图上传图床失败 job=%s type=%s", job.id, type(exc).__name__)
        return False
    job.public_url = url
    job.uploaded_at = now_ts()
    job.upload_error = ""
    return True
def upload_job_result(db: Session, job_id: str) -> dict[str, Any]:
    job = get_job(db, job_id)
    if job.status != "ready":
        raise errors.AppError(
            errors.CONFLICT_BUSY,
            f"任务还没生成完成，不能上传（当前状态 {job.status}）",
            status=409, details={"id": job.id, "status": job.status})
    if (job.public_url or "").strip():
        return {"job": serialize(job)}
    if not _upload_result(db, job):
        raise errors.AppError(
            errors.UPSTREAM_ERROR,
            job.upload_error or "图片上传失败",
            status=502, details={"id": job.id})
    job.updated_at = now_ts()
    db.flush()
    return {"job": serialize(job)}
def translate(db: Session, payload: Mapping[str, Any],
              *, operator_id: int | None = None,
              owner_operator_id: int | None = None,
              _skip_reserve: bool = False) -> dict[str, Any]:
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise errors.validation("items 必须是非空数组", field="items")
    if len(items) > 200:
        raise errors.validation("一次最多提交 200 张图片", field="items", value=len(items))
    _all_kept = bool(items) and all(
        isinstance(item, Mapping) and str(item.get("action") or "") == "keep"
        for item in items)
    if not _all_kept:
        _api_key()
    default_size = str(payload.get("size") or "1:1")
    if default_size not in IMAGE_SIZES:
        raise errors.validation("size 只能是 1:1 / 16:9 / 9:16", field="size", value=default_size)
    retry_ocr = payload.get("retryOcr") is True
    batch_id = str(payload.get("batchId") or "").strip()
    if len(batch_id) > 32:
        raise errors.validation("batchId 不能超过 32 个字符", field="batchId")
    if not batch_id:
        from core.utils import new_batch_id
        batch_id = new_batch_id("imgb")
    busy = (db.query(ImageJob)
            .filter(ImageJob.batch_id == batch_id,
                    ImageJob.status.in_(("queued", "submitted"))).count())
    if busy:
        raise errors.busy(f"批次 {batch_id} 还有 {busy} 个任务在处理中",
                          batchId=batch_id, running=busy)
    if retry_ocr:
        unsafe = (db.query(ImageJob)
                  .filter(ImageJob.status == "unknown",
                          ImageJob.batch_id == batch_id).count())
        if unsafe:
            raise errors.AppError(
                errors.RETRY_UNSAFE,
                f"批次 {batch_id} 有 {unsafe} 个任务结果未确认（可能已扣费），已拒绝重复提交",
                status=422, details={"ungoverned": unsafe},
            )
    results: list[dict[str, Any]] = []
    reused = 0
    accepted = 0
    pending: list[tuple[ImageJob, bytes]] = []
    prompt = translation_prompt(str(payload.get("language") or "ms"))
    limit = budget_limit(db)
    reserved_now = reserved_total(db)
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise errors.validation(f"第 {index + 1} 项不是对象", field=f"items[{index}]")
        source = str(item.get("source") or "").strip()
        if source not in ("main", "detail", "sku"):
            raise errors.validation(f"第 {index + 1} 项的 source 只能是 main / detail / sku",
                                    field=f"items[{index}].source", value=source)
        size = str(item.get("size") or default_size)
        if size not in IMAGE_SIZES:
            raise errors.validation(f"第 {index + 1} 项的 size 无效",
                                    field=f"items[{index}].size", value=size)
        action = str(item.get("action") or "").strip()
        if action not in ("", "keep", "translate"):
            raise errors.validation(
                f"第 {index + 1} 项的 action 只能是 keep / translate",
                field=f"items[{index}].action", value=action)
        if action == "keep":
            results.append({"index": index, "status": "skipped",
                            "reason": "人工标记为保留，不翻译",
                            "url": str(item.get("url") or "")})
            continue
        url = str(item.get("url") or "").strip()
        raw_b64 = item.get("imageBase64")
        if not url and not raw_b64:
            raise errors.validation(f"第 {index + 1} 项必须给 url 或 imageBase64",
                                    field=f"items[{index}].url")
        raw = _decode_base64(str(raw_b64)) if raw_b64 else _fetch_source(url)
        if not raw:
            raise errors.upstream("原图内容为空")
        raw = _gif_to_jpeg(raw)
        raw = _shrink(raw)
        if _image_type(raw) is None:
            head = raw[:12].hex() if raw else "(空)"
            logging.getLogger(__name__).warning(
                "图片格式无法识别 source=%s index=%s url=%s bytes=%d head=%s preview=%r",
                source, index, str(url)[:120], len(raw), head,
                raw[:80].decode("utf-8", "replace") if raw else "")
            raise errors.unprocessable(
                "图片格式须为 PNG、JPEG 或 WebP",
                details={"index": index, "url": url})
        digest = image_job_id(raw, IMAGE_MODEL, prompt, size)
        if owner_operator_id is not None:
            digest = sha256_hex(
                f"{digest}:{owner_operator_id}:{item.get('productId') or ''}".encode())
        else:
            digest = sha256_hex(
                f"{digest}:{item.get('productId') or ''}".encode())
        existing = db.query(ImageJob).filter(ImageJob.id == digest).one_or_none()
        if (existing is not None and owner_operator_id is not None
                and existing.operator_id != owner_operator_id):
            raise errors.AppError(errors.FORBIDDEN,
                                  "该图片任务不属于当前学员，不能复用", status=403)
        if existing is not None and existing.status == "ready":
            results.append({**serialize(existing), "reused": True})
            reused += 1
            continue
        if existing is not None and existing.status == "unknown":
            results.append({**serialize(existing), "reused": True,
                            "reason": "结果未确认，可能已产生费用；不会重复扣费重试"})
            reused += 1
            continue
        if existing is not None and existing.status in ("queued", "submitted"):
            results.append({**serialize(existing), "reused": True})
            reused += 1
            continue
        job = existing
        if job is None:
            if reserved_now + UNIT_MILLIYUAN > limit:
                raise errors.AppError(
                    errors.IMAGE_BUDGET_EXCEEDED,
                    f"图片预扣费将超过上限 {limit / 1000:.2f} 元，"
                    f"已用 {reserved_now / 1000:.2f} 元",
                    status=402,
                    details={"requiredMilliyuan": UNIT_MILLIYUAN,
                             "reservedMilliyuan": reserved_now,
                             "limitMilliyuan": limit},
                )
            reserved_now += UNIT_MILLIYUAN
            job = ImageJob(
                id=digest,
                batch_id=batch_id,
                product_id=_product_id(db, item.get("productId")),
                detail_id=str(item.get("detailId") or ""),
                source=source,
                source_url=url,
                source_sha256=sha256_hex(raw),
                status="queued",
                model=IMAGE_MODEL,
                prompt=prompt,
                size=size,
                reserved_milliyuan=UNIT_MILLIYUAN,
                message="已排队",
                attempt=0,
                operator_id=operator_id,
                created_at=now_ts(),
                updated_at=now_ts(),
            )
            db.add(job)
            db.flush()
        else:
            job.batch_id = batch_id
            job.status = "queued"
            job.message = "重新排队"
            job.attempt = int(job.attempt or 0) + 1
            job.retry_of = job.retry_of or job.id
            job.updated_at = now_ts()
            db.flush()
        pending.append((job, _spill_to_temp(raw)))
    if pending and not _skip_reserve:
        _reserve_slot(db)
    outcomes: dict[int, dict[str, Any] | Exception] = {}
    def _submit_guarded(raw, size, *, prompt):
        user_slot = _user_submit_slot(operator_id)
        if user_slot is None:
            with _GLOBAL_SUBMIT_SLOTS:
                return _submit(raw, size, prompt=prompt)
        with user_slot, _GLOBAL_SUBMIT_SLOTS:
            return _submit(raw, size, prompt=prompt)
    if pending:
        if len(pending) == 1:
            job, raw_path = pending[0]
            try:
                outcomes[0] = _submit_guarded(_read_spilled(raw_path), job.size,
                                              prompt=job.prompt or prompt)
            except Exception as exc:  # noqa: BLE001 - 统一在下方处理
                outcomes[0] = exc
            finally:
                _drop_spilled(raw_path)
        else:
            from concurrent.futures import ThreadPoolExecutor
            def _submit_spilled(index: int, job: Any, path: Any) -> int:
                try:
                    outcomes[index] = _submit_guarded(
                        _read_spilled(path), job.size, prompt=job.prompt or prompt)
                except Exception as exc:  # noqa: BLE001
                    outcomes[index] = exc
                finally:
                    _drop_spilled(path)
                return index
            with ThreadPoolExecutor(max_workers=IMAGE_CONCURRENCY,
                                    thread_name_prefix="img") as pool:
                futures = [
                    pool.submit(_submit_spilled, index, job, path)
                    for index, (job, path) in enumerate(pending)
                ]
                for future in futures:
                    try:
                        future.result()
                    except Exception as exc:  # noqa: BLE001
                        logging.getLogger(__name__).warning(
                            "图片提交线程异常：%s", exc)
    for index, (job, _raw) in enumerate(pending):
        outcome = outcomes.get(index)
        if isinstance(outcome, Exception):
            exc = outcome
            if isinstance(exc, errors.AppError):
                job.status = ("unknown"
                              if exc.code == errors.UPSTREAM_UNKNOWN_RESULT
                              else "failed")
                message = exc.message
            else:
                job.status = "unknown"
                message = f"提交异常（{type(exc).__name__}），结果未确认"
            job.message = message[:500]
            job.error = message[:500]
            job.updated_at = now_ts()
            db.flush()
            results.append({**serialize(job), "reused": False})
            continue
        outcome = outcome or {}
        if outcome["status"] == "ready" and outcome.get("image"):
            job.filename = _write_result(outcome["image"], job.id)
            job.status = "ready"
            job.result_url = f"/api/v1/images/jobs/{job.id}/file"
            job.ready_at = now_ts()
            job.message = "翻译完成"
            job.task_id = outcome.get("taskId") or job.task_id
            _upload_result(db, job)
            accepted += 1
        else:
            job.status = "submitted"
            job.task_id = outcome.get("taskId") or job.task_id
            job.upstream_status = outcome.get("upstreamStatus") or "processing"
            job.message = "图片任务已提交，正在查询上游结果"
            accepted += 1
        job.updated_at = now_ts()
        db.flush()
        results.append({**serialize(job), "reused": False})
    db.flush()
    state = usage(db)
    return {
        "batchId": batch_id,
        "accepted": accepted,
        "reused": reused,
        "jobs": results,
        "budget": state["budget"],
        "rate": {key: state[key] for key in ("usedThisMinute", "usedThisHour",
                                             "usedToday", "budgets")},
        "jobsUrl": f"/api/v1/images/jobs?batchId={batch_id}",
    }
def refresh(db: Session, job_id: str) -> dict[str, Any]:
    job = get_job(db, job_id)
    if job.status not in ("submitted", "queued") or not job.task_id:
        return {"job": serialize(job), "progress": _progress(job)}
    outcome = query_task(str(job.task_id))
    if outcome["status"] == "ready" and outcome.get("image"):
        job.filename = _write_result(outcome["image"], job.id)
        job.status = "ready"
        job.result_url = f"/api/v1/images/jobs/{job.id}/file"
        job.ready_at = now_ts()
        job.message = "翻译完成"
        job.upstream_status = outcome.get("upstreamStatus") or "succeeded"
        _upload_result(db, job)
        residue = _chinese_residue(job.filename)
        if residue:
            job.message = residue
    elif outcome["status"] == "failed":
        job.status = "failed"
        job.message = str(outcome.get("message") or "上游任务失败")[:500]
        job.upstream_status = outcome.get("upstreamStatus") or "failed"
    else:
        job.upstream_status = outcome.get("upstreamStatus") or "processing"
        job.message = "图片任务已提交，正在查询上游结果"
    job.updated_at = now_ts()
    db.flush()
    return {"job": serialize(job), "progress": _progress(job)}
def _progress(job: ImageJob) -> dict[str, Any] | None:
    if job.status not in ("queued", "submitted"):
        return None
    elapsed = max(0.0, now_ts() - float(job.created_at or now_ts()))
    return {"polledAt": now_ts(), "elapsedSeconds": round(elapsed, 1),
            "estimateSeconds": 25}
def result_file(db: Session, job_id: str) -> tuple[Path, str]:
    job = get_job(db, job_id)
    if job.status != "ready":
        raise errors.not_found(f"任务 {job_id} 还没有结果文件（当前状态 {job.status}）",
                               id=job_id)
    if not job.filename:
        raise errors.AppError(errors.RESULT_FILE_MISSING,
                              "任务标记为完成但本地文件缺失，禁止自动重新提交",
                              status=404, details={"id": job_id})
    target = get_settings().image_results_dir / job.filename
    if not target.is_file():
        raise errors.AppError(errors.RESULT_FILE_MISSING,
                              "任务标记为完成但本地文件缺失，禁止自动重新提交",
                              status=404, details={"id": job_id})
    return target, job.filename
def reconcile(db: Session, job_ids: Iterable[str] | None = None) -> dict[str, Any]:
    query = db.query(ImageJob).filter(ImageJob.status.in_(("submitted", "queued")),
                                      ImageJob.task_id.is_not(None))
    if job_ids:
        wanted = [str(item) for item in job_ids]
        query = query.filter(ImageJob.id.in_(wanted))
    checked = 0
    ready = 0
    still = 0
    failed = 0
    for job in query.all():
        checked += 1
        try:
            outcome = query_task(str(job.task_id))
        except errors.AppError:
            still += 1
            continue
        if outcome["status"] == "ready" and outcome.get("image"):
            job.filename = _write_result(outcome["image"], job.id)
            job.status = "ready"
            job.result_url = f"/api/v1/images/jobs/{job.id}/file"
            job.ready_at = now_ts()
            job.message = "翻译完成"
            _upload_result(db, job)
            ready += 1
        elif outcome["status"] == "failed":
            job.status = "failed"
            job.message = str(outcome.get("message") or "上游任务失败")[:500]
            failed += 1
        else:
            still += 1
        job.updated_at = now_ts()
        db.flush()
    return {"checked": checked, "ready": ready, "pending": still, "failed": failed}
