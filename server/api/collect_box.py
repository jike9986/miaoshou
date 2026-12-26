from __future__ import annotations
import logging
import secrets
import threading
from collections.abc import Mapping
from typing import Any
from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from api.deps import CredentialsHeader, DbSession, OperatorDep, require_permission, require_writable
from core import errors
from core.utils import now_ts, product_key
from schemas.requests import (
    AssignSiteItemsRequest,
    BatchClaimRequest,
    ClaimRequest,
    ProcessRequest,
)
from services import account_service, audit_service, collect_box_service
logger = logging.getLogger("aohuang.api")
router = APIRouter(prefix="/collect-box", tags=["采集箱"])
_image_semaphores: dict[int, threading.Semaphore] = {}
_image_semaphore_lock = threading.Lock()
_image_semaphore_limits: dict[int, int] = {}
IMAGE_RESUME_BATCH = 20
_RUNNING_STALE_SECONDS = 480
_GLOBAL_IMAGE_TASK_SLOTS = threading.BoundedSemaphore(20)
def _process_slots_limit() -> int:
    import os as _os
    cores = _os.cpu_count() or 4
    return max(2, int(_os.environ.get("AOHUANG_PROCESS_SLOTS", "") or (cores - 1)))
_PROCESS_SLOTS = threading.BoundedSemaphore(_process_slots_limit())
def _limited_process_slot(func):
    import functools
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _PROCESS_SLOTS:
            return func(*args, **kwargs)
    return wrapper
def _acquire_global_image_slot(timeout: float = 1800.0) -> bool:
    return _GLOBAL_IMAGE_TASK_SLOTS.acquire(timeout=timeout)
def _release_global_image_slot() -> None:
    try:
        _GLOBAL_IMAGE_TASK_SLOTS.release()
    except ValueError:
        pass
def _writeback_limit(concurrency: int | None, *, privileged: bool) -> int:
    from services import image_service
    cap = (image_service.TEACHER_WRITEBACK_CONCURRENCY if privileged
           else image_service.MEMBER_WRITEBACK_CONCURRENCY)
    raw = int(concurrency or 0)
    if raw <= 0:
        return cap
    return max(1, min(cap, raw))
def _reset_image_semaphore(concurrency: int, *, privileged: bool = False,
                           key: int | None = None) -> int:
    limit = _writeback_limit(concurrency, privileged=privileged)
    slot_key = int(key or 0)
    with _image_semaphore_lock:
        existing = _image_semaphores.get(slot_key)
        current = _image_semaphore_limits.get(slot_key)
        if existing is None or current is None or limit > current:
            _image_semaphores[slot_key] = threading.Semaphore(limit)
            _image_semaphore_limits[slot_key] = limit
            return limit
        return current
def _image_semaphore_for(key: int | None) -> threading.Semaphore:
    with _image_semaphore_lock:
        return _image_semaphores.setdefault(int(key or 0), threading.Semaphore(1))
@router.get("", summary="分页查询采集箱（扫描即查询）")
def list_collect_box(
    db: DbSession,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    status: str = "notPublished",
    keyword: str = "",
    shopId: str | None = None,
    site: str | None = None,
    sort: str = "default",
    refresh: bool = False,
    accountId: str | None = None,
    credentials: CredentialsHeader = None,
) -> dict[str, Any]:
    account = account_service.resolve_account(db, accountId, credentials)
    return collect_box_service.list_items(
        db, account, page=page, page_size=pageSize, status=status,
        keyword=keyword or "", shop_id=shopId, site=site, sort=sort,
        force_refresh=refresh)
@router.post("/site/assign", summary="把采集箱里所有未分配店铺的商品认领到目标店铺",
             dependencies=[require_permission("process")])
def assign_site_items(
    payload: AssignSiteItemsRequest,
    db: DbSession,
    operator: OperatorDep,
    credentials: CredentialsHeader = None,
    accountId: str | None = None,
) -> dict[str, Any]:
    require_writable(db)
    account = account_service.resolve_account(db, payload.accountId or accountId, credentials)
    from services import collect_box_service
    target_shop = str(payload.targetShopId or "").strip()
    if not target_shop:
        raise errors.validation("请选择默认店铺", field="targetShopId")
    result = collect_box_service.claim_site_batch(
        db, account, target_shop_id=target_shop,
        max_items=int(payload.maxItems or 200))
    if result["claimed"]:
        audit_service.record(
            db, operator=operator, action="warehouse.claim", target_kind="product",
            target_id=f"site-batch:{target_shop}",
            account_id=account.id if account else None, shop_id=target_shop,
            detail={"claimed": result["claimed"], "failed": result["failed"],
                    "total": result["total"]})
        db.commit()
    return result
@router.get("/{detail_id}", summary="采集箱单件详情（含 ossMd5 / SKU / 诊断）")
def collect_box_detail(
    detail_id: str,
    db: DbSession,
    shopId: str = Query(description="明细只在店铺维度唯一"),
    mode: str = "shop",
    accountId: str | None = None,
    credentials: CredentialsHeader = None,
) -> dict[str, Any]:
    account = account_service.resolve_account(db, accountId, credentials)
    if not str(shopId or "").strip():
        raise errors.validation("缺少 shopId 参数", field="shopId")
    return collect_box_service.detail(db, account, detail_id=detail_id,
                                      shop_id=shopId, mode=mode)
@router.post("/{detail_id}/claim", summary="认领进目标店铺采集箱（不发布）",
             dependencies=[require_permission("claim")])
def claim(
    detail_id: str,
    payload: ClaimRequest,
    db: DbSession,
    operator: OperatorDep,
    shopId: str = Query(description="来源店铺"),
    credentials: CredentialsHeader = None,
) -> dict[str, Any]:
    require_writable(db)
    account = account_service.resolve_account(db, payload.accountId, credentials)
    if not str(shopId or "").strip():
        raise errors.validation("缺少 shopId 参数", field="shopId")
    key = product_key(detail_id, shopId)
    with audit_service.guard(db, operator=operator, action="warehouse.claim",
                             target_kind="product", target_id=key,
                             account_id=account.id if account else None,
                             shop_id=shopId):
        result = collect_box_service.claim(
            db, account, detail_id=detail_id, shop_id=shopId,
            target_shop_id=payload.targetShopId,
            mark_collected=payload.markCollected)
    audit_service.record(
        db, operator=operator, action="warehouse.claim", target_kind="product",
        target_id=key, account_id=account.id if account else None, shop_id=shopId,
        detail={"targetShopId": payload.targetShopId or "",
                "claimed": bool(result.get("claimed"))})
    db.commit()
    return result
@router.post("/{detail_id}/process", summary="处理一件商品并入仓（拉详情→定价→入库）",
             dependencies=[require_permission("automation")])
@_limited_process_slot
def process(
    detail_id: str,
    payload: ProcessRequest,
    db: DbSession,
    operator: OperatorDep,
    credentials: CredentialsHeader = None,
    accountId: str | None = None,
) -> dict[str, Any]:
    require_writable(db)
    account = account_service.resolve_account(db, payload.accountId or accountId, credentials)
    from services import warehouse_service
    from services.account_service import account_client, map_upstream_error
    from services.miaoshou import MiaoshouError
    resolved_shop_id = str(payload.shopId or "").strip()
    if not resolved_shop_id:
        target_shop = str(getattr(payload, "targetShopId", "") or "").strip()
        if not target_shop:
            raise errors.validation(
                "这件商品还没分配到店铺。请在处理设置里选择「默认店铺」，"
                "或先去妙手采集箱把它分配到店铺。",
                field="shopId")
        from services import collect_box_service
        resolved_shop_id = collect_box_service.claim_site_item(
            db, account, detail_id=detail_id, target_shop_id=target_shop)
    key = product_key(detail_id, resolved_shop_id)
    client = account_client(account)
    try:
        with audit_service.guard(db, operator=operator, action="warehouse.import",
                                 target_kind="product", target_id=key,
                                 account_id=account.id if account else None,
                                 shop_id=resolved_shop_id):
            product = warehouse_service.save_from_collect_box(
                db, account, client, detail_id=detail_id, shop_id=resolved_shop_id,
                language=payload.language or "", group_id=payload.groupId,
                price_template=payload.template, exchange_rate=payload.exchangeRate,
                enforce_pre_save=bool(payload.save),
                allow_title_review=bool(payload.allowTitleReview),
                allow_image_review=bool(payload.allowImageReview),
                skip_image_review=bool(payload.skipImageReview),
                operator_id=getattr(operator, "id", None),
                automation_result=True,
                image_limits={
                    "main": int(payload.mainImageCount or 0),
                    "sku": int(payload.skuImageCount or 0),
                    "detail": int(payload.detailImageCount or 0),
                },
                common_detail_id=payload.commonCollectBoxDetailId)
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    finally:
        client.close()
    image_result: dict[str, Any] | None = None
    bg_image_job: dict[str, Any] | None = None
    images_done = False
    if payload.processImages and payload.save:
        from models import Product  # noqa: F401 - 下面只有 images_done 分支之外才用
        from services import draft_mark_service
        _want_total = (int(payload.mainImageCount or 0)
                       + int(payload.skuImageCount or 0)
                       + int(payload.detailImageCount or 0))
        images_done = draft_mark_service.image_already_done(
            db, account_id=int(account.id), detail_id=str(detail_id),
            shop_id=str(resolved_shop_id),
            expected_total=_want_total if _want_total else None)
        if images_done:
            logger.info("图片已处理过，跳过图片翻译 detailId=%s", detail_id)
            image_result = {"queued": False, "completed": True, "skipped": True,
                            "reason": "该商品图片已处理过，本次跳过",
                            "requested": 0, "submitted": 0, "failed": 0, "jobs": []}
    if payload.processImages and payload.save and not images_done:
        from models import Product
        row = db.query(Product).filter(Product.id == int(product["id"])).one()
        row.automation_images = {
            "queued": True, "completed": False, "requested": 0, "submitted": 0,
            "failed": 0, "jobs": [], "generation": secrets.token_hex(16),
            "revision": row.revision, "startedAt": now_ts(),
        }
        product["draftVerified"] = bool(row.draft_verified_revision is not None)
        bg_image_job = {
            "productId": int(row.id),
            "detailId": str(row.detail_id or ""),
            "operatorId": getattr(operator, "id", None),
            "generation": row.automation_images["generation"],
            "allowedRevisions": [row.revision + delta for delta in range(0, 6)],
            "limits": {
                "main": int(payload.mainImageCount or 0),
                "sku": int(payload.skuImageCount or 0),
                "detail": int(payload.detailImageCount or 0),
            },
        }
        image_result = {"queued": True, "completed": False, "requested": 0,
                        "submitted": 0, "failed": 0, "jobs": []}
    if not payload.save:
        db.rollback()
        return {"saved": False, "product": product}
    db.commit()
    audit_service.record(
        db, operator=operator, action="warehouse.import",
        target_kind="product", target_id=key,
        account_id=account.id if account else None, shop_id=payload.shopId,
        detail={"title": str(product.get("title") or "")[:80],
                "language": str(payload.language or "")[:16],
                "template": str(payload.template or "")[:64],
                "images": (image_result or {}).get("submitted") or 0
                if isinstance(image_result, dict) else 0})
    db.commit()
    if bg_image_job is not None:
        from services import image_service
        _reset_image_semaphore(
            payload.itemConcurrency,
            privileged=image_service._operator_is_privileged(
                getattr(operator, "id", None) or 0),
            key=getattr(operator, "id", None) or 0)
        _spawn_image_translation(bg_image_job)
    return {"saved": True, "product": product, "images": image_result}
def _as_number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return round(float(str(value).strip()), 6)
    except (TypeError, ValueError):
        return None
def _draft_identity_changed(saved: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    if not isinstance(saved, Mapping) or not isinstance(current, Mapping):
        return True
    if str(saved.get("title") or "") != str(current.get("title") or ""):
        return True
    if str(saved.get("cid") or "") != str(current.get("cid") or ""):
        return True
    for field in ("weight", "packageLength", "packageWidth", "packageHeight"):
        if _as_number(saved.get(field)) != _as_number(current.get(field)):
            return True
    return False
def _resume_stuck_image_jobs() -> list[int]:
    import secrets as _secrets
    from db.session import SessionLocal
    from models import Product
    db = SessionLocal()
    resumed: list[int] = []
    try:
        rows = (db.query(Product)
                .filter(Product.deleted_at.is_(None))
                .all())
        stuck: list[Any] = []
        for row in rows:
            ai = dict(row.automation_images or {})
            if ai.get("queued") is not True:
                continue
            if ai.get("running") is True:
                ai["running"] = False
                row.automation_images = ai
                db.add(row)
            stuck.append(row)
        if stuck:
            db.commit()
        if len(stuck) > IMAGE_RESUME_BATCH:
            logger.warning(
                "启动恢复：%d 个图片任务排队，本次只拉起前 %d 个，其余等下次",
                len(stuck), IMAGE_RESUME_BATCH)
        for row in stuck[:IMAGE_RESUME_BATCH]:
            ai = row.automation_images or {}
            job = {
                "productId": int(row.id),
                "detailId": str(row.detail_id or ""),
                "operatorId": row.operator_id,
                "generation": ai.get("generation") or _secrets.token_hex(16),
                "allowedRevisions": [row.revision + d for d in range(0, 6)],
                "limits": {
                    "main": 9, "sku": 9, "detail": 9,
                },
            }
            from services import image_service
            _reset_image_semaphore(
                0,
                privileged=image_service._operator_is_privileged(
                    int(row.operator_id or 0)),
                key=int(row.operator_id or 0))
            _spawn_image_translation(job)
            resumed.append(row.id)
            logger.info("重启恢复图片线程 product=%s detailId=%s",
                        row.id, row.detail_id)
    finally:
        db.close()
    return resumed
def _spawn_image_translation(job: dict[str, Any]) -> None:
    import threading
    threading.Thread(target=_run_image_translation_guarded, args=(job,),
                     name=f"imgtr-{job.get('productId')}", daemon=True).start()
def _clear_running_flag(product_id: int) -> None:
    if not product_id:
        return
    from db.session import SessionLocal
    from models import Product
    db = SessionLocal()
    try:
        row = db.get(Product, int(product_id))
        if row is None:
            return
        ai = dict(row.automation_images or {})
        if ai.get("running") is True:
            ai["running"] = False
            row.automation_images = ai
            db.commit()
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响主流程
        db.rollback()
        logger.warning("清除 running 标记失败 product=%s：%s", product_id, exc)
    finally:
        db.close()
def _run_image_translation_guarded(job: dict[str, Any]) -> None:
    key = int(job.get("operatorId") or 0)
    product_id = int(job.get("productId") or 0)
    acquired = False
    try:
        acquired = _acquire_global_image_slot(timeout=60.0)
        if not acquired:
            logger.info("图片任务等不到并发名额，让出 product=%s（续批稍后重试）",
                        product_id)
            _clear_running_flag(product_id)
            return
        with _image_semaphore_for(key):
            _run_image_translation(job)
    finally:
        if acquired:
            _release_global_image_slot()
        try:
            _pump_stuck_image_jobs()
        except Exception as exc:  # noqa: BLE001 - 续批失败不能影响已完成的
            logger.warning("续批图片任务失败：%s", exc)
def _pump_stuck_image_jobs(limit: int | None = None) -> list[int]:
    import secrets as _secrets
    from db.session import SessionLocal
    from models import Product
    from services import image_service
    budget = IMAGE_RESUME_BATCH if limit is None else int(limit)
    db = SessionLocal()
    started: list[int] = []
    try:
        rows = (db.query(Product)
                .filter(Product.deleted_at.is_(None))
                .all())
        for row in rows:
            if len(started) >= budget:
                break
            ai = dict(row.automation_images or {})
            if ai.get("queued") is not True:
                continue
            if ai.get("running") is True:
                started_at = float(ai.get("runningAt") or 0)
                if started_at and now_ts() - started_at < _RUNNING_STALE_SECONDS:
                    continue
                logger.warning("清除僵尸 running 标记 product=%s（占用 %.0f 秒）",
                               row.id, now_ts() - started_at if started_at else -1)
                ai["running"] = False
            import json as _json
            from sqlalchemy import text as _sql
            new_ai = {**ai, "running": True, "runningAt": now_ts()}
            claimed = db.execute(
                _sql("""
                    update products
                       set automation_images = cast(:ai as json)
                     where id = :pid
                       and (automation_images is null
                            or automation_images->>'running' is distinct from 'true')
                """),
                {"ai": _json.dumps(new_ai, ensure_ascii=False), "pid": row.id},
            ).rowcount
            db.commit()
            if claimed != 1:
                continue
            job = {
                "productId": int(row.id),
                "detailId": str(row.detail_id or ""),
                "operatorId": row.operator_id,
                "generation": ai.get("generation") or _secrets.token_hex(16),
                "allowedRevisions": [row.revision + d for d in range(0, 6)],
                "limits": {"main": 9, "sku": 9, "detail": 9},
            }
            _reset_image_semaphore(
                0,
                privileged=image_service._operator_is_privileged(
                    int(row.operator_id or 0)),
                key=int(row.operator_id or 0))
            _spawn_image_translation(job)
            started.append(row.id)
            logger.info("续批图片线程 product=%s detailId=%s", row.id, row.detail_id)
    finally:
        db.close()
    return started
def _run_image_translation(job: dict[str, Any]) -> None:
    import time
    from copy import deepcopy
    from core.locks import hold_for_session
    from db.session import SessionLocal
    from models import Account, ImageJob, Operator, Product
    from services import (
        automation_run_service,
        image_service,
        product_service,
        warehouse_service,
    )
    db = SessionLocal()
    product_id = int(job["productId"])
    generation = job["generation"]
    try:
        row = db.get(Product, product_id)
        if (row is None or (row.automation_images or {}).get("generation") != generation
                or row.automation_images.get("queued") is not True):
            return
        base_revision = row.automation_images["revision"]
        def current_generation() -> bool:
            hold_for_session(db, [f"automation-image-result:{product_id}"])
            db.refresh(row)
            current = row.automation_images or {}
            if current.get("generation") != generation or current.get("queued") is not True:
                logger.info(
                    "图片线程退出 product=%s：generation 不匹配或已取消"
                    "（当前=%s 期望=%s queued=%s）",
                    product_id, str(current.get("generation"))[:8],
                    str(generation)[:8], current.get("queued"))
                return False
            allowed = set(job.get("allowedRevisions") or [base_revision])
            if row.revision not in allowed or row.operator_id != job.get("operatorId"):
                raise errors.AppError(
                    "CONFLICT", "图片处理期间商品被其他人改动，请刷新核对", status=409)
            owner = (db.query(Operator).populate_existing()
                     .filter_by(id=row.operator_id).one_or_none())
            if (owner is None or not owner.enabled
                    or not account_service.has_account_access(db, row.account_id, owner.id)):
                raise errors.AppError(
                    "CONFLICT", "账号绑定或操作权限已变化，未继续提交图片", status=409)
            return True
        owner = db.get(Operator, row.operator_id)
        if (row.operator_id != job.get("operatorId")
                or owner is None or not owner.enabled
                or not account_service.has_account_access(db, row.account_id, owner.id)):
            raise errors.AppError(
                "CONFLICT", "商品归属或账号绑定已变化，未继续提交图片", status=409)
        saved_payload = deepcopy(row.payload) if isinstance(row.payload, dict) else {}
        limits = job.get("limits") or {}
        picked = warehouse_service.select_translatable_images(
            saved_payload, main_limit=int(limits.get("main") or 0),
            detail_limit=int(limits.get("detail") or 0),
            sku_limit=int(limits.get("sku") or 0))
        product_map = {"id": row.id, "detailId": row.detail_id}
        state = deepcopy(row.automation_images)
        job_ids: list[str] = []
        if not current_generation():
            return
        for source in ("main", "sku", "detail"):
            urls = (picked.get(source) or [])[:int(limits.get(source) or 0)]
            if not urls:
                continue
            if not current_generation():
                return
            result = warehouse_service.attach_image_translation(
                db, product_map, limit=len(urls), source_images=urls,
                source=source, operator_id=job.get("operatorId"))
            if not current_generation():
                return
            state["requested"] += int(result.get("requested") or 0)
            state["submitted"] += int(result.get("submitted") or 0)
            state["failed"] += int(result.get("failed") or 0)
            state["jobs"].extend(result.get("jobs") or [])
            job_ids.extend(str(item["id"]) for item in result.get("jobs") or []
                           if item.get("id"))
            if result.get("reason"):
                state["reason"] = str(result["reason"])[:300]
            row.automation_images = dict(state)
            db.commit()
            if state["failed"] and not state["submitted"]:
                raise errors.AppError(
                    "IMAGE_FAILED",
                    state.get("reason") or "部分图片未能提交翻译，请核对后重试",
                    status=409)
        job_ids = list(dict.fromkeys(job_ids))
        if state["requested"] and not state["submitted"] and not job_ids:
            raise errors.AppError("IMAGE_FAILED", "图片翻译没有返回可核对的任务", status=409)
        deadline = time.monotonic() + 480
        while job_ids:
            jobs = db.query(ImageJob).filter(ImageJob.id.in_(job_ids)).populate_existing().all()
            if (len(jobs) != len(job_ids)
                    or any(item.product_id != product_id
                           or item.operator_id != job.get("operatorId") for item in jobs)):
                raise errors.AppError(
                    "IMAGE_FAILED", "图片任务归属发生变化，已阻止发布", status=409)
            broken = [item for item in jobs if item.status in {"failed", "unknown"}]
            if broken:
                reasons = "；".join(
                    str(item.message or item.error or item.status)[:60]
                    for item in broken[:3])
                state["reason"] = f"{len(broken)} 张图片未完成：{reasons}"[:300]
            state["jobs"] = [image_service.serialize(item) for item in jobs]
            pending = [item for item in jobs if item.status != "ready"]
            if not pending:
                break
            if time.monotonic() >= deadline:
                raise errors.AppError(
                    "IMAGE_TIMEOUT", "图片处理超时，结果待核对，未自动重新提交", status=409)
            for item in pending:
                image_service.refresh(db, item.id)
            if not current_generation():
                return
            row.automation_images = dict(state)
            db.commit()
            time.sleep(4)
        hold_for_session(db, [f"automation-image-result:{product_id}"])
        db.refresh(row)
        if ((row.automation_images or {}).get("generation") != generation
                or row.automation_images.get("queued") is not True):
            return
        if row.operator_id != job.get("operatorId"):
            raise errors.AppError(
                "CONFLICT", "图片处理期间商品归属发生变化，请重新核对", status=409)
        owner = db.get(Operator, row.operator_id)
        account = db.get(Account, row.account_id)
        if (owner is None or not owner.enabled or account is None
                or not account_service.has_account_access(db, account.id, owner.id)):
            raise errors.AppError(
                "CONFLICT", "账号绑定或操作权限已变化，未继续保存草稿", status=409)
        payload = deepcopy(saved_payload)
        applied = warehouse_service.apply_image_results(db, row, payload, job_ids=job_ids)
        if applied.get("error"):
            raise errors.AppError(
                "IMAGE_UPLOAD_FAILED", "译文图片尚未完整上传，未继续保存或发布", status=409)
        if applied.get("missing"):
            state["missing"] = len(applied["missing"])
            row.automation_images = dict(state)
            db.commit()
        client = account_service.account_client(account)
        try:
            fresh = product_service.detail_block(client.shop_detail(row.detail_id, row.shop_id))
            original = fresh["info"]
            if not original or _draft_identity_changed(saved_payload, original):
                raise errors.AppError(
                    "CONFLICT", "图片处理期间商品被其他人改动，请刷新核对", status=409)
            if applied.get("replaced"):
                warehouse_service._save_processed_draft(
                    client, detail_id=row.detail_id, shop_id=row.shop_id,
                    oss_md5=fresh["ossMd5"], payload=payload, original=original,
                    coverage=(payload.get("translation") or {}).get("coverage") or {},
                    pricing_enabled=True)
                row.payload = payload
                row.images = product_service.main_images(payload)
                row.detail_images = product_service.detail_images(payload)
                row.sku_properties = product_service.sku_properties(payload)
                if row.images:
                    row.cover = row.images[0]
                row.revision += 1
        finally:
            client.close()
        hold_for_session(db, [f"automation-image-result:{product_id}"])
        from sqlalchemy import text as _text
        _live_rev = db.execute(
            _text("select revision from products where id = :pid"),
            {"pid": product_id},
        ).scalar()
        row.draft_verified_revision = row.revision
        row.automation_images = {**state, "queued": False, "completed": True,
                                 "failed": 0, "running": False}
        automation_run_service.complete_image_processing(db, row)
        db.commit()
        try:
            from services import draft_mark_service
            draft_mark_service.mark_image_done(
                account_id=int(row.account_id),
                detail_id=str(row.detail_id or ""),
                shop_id=str(row.shop_id or ""),
                total=int((state or {}).get("requested")
                          or (state or {}).get("submitted") or 0))
        except Exception as mark_exc:  # noqa: BLE001 - 标记失败不影响结果
            logger.warning("图片标记写入失败 product=%s：%s", product_id, mark_exc)
        except BaseException as mark_exc:  # noqa: BLE001 - 连 KeyboardInterrupt 都不许改状态
            logger.warning("图片标记写入中断 product=%s：%s", product_id, mark_exc)
    except Exception as exc:  # noqa: BLE001 - never publish an unverified background result
        db.rollback()
        hold_for_session(db, [f"automation-image-result:{product_id}"])
        row = db.get(Product, product_id)
        if row is not None:
            db.refresh(row)
            _ai = row.automation_images or {}
            _already_ok = (_ai.get("completed") is True
                           and int(_ai.get("failed") or 0) == 0
                           and row.draft_verified_revision == row.revision)
            if _already_ok:
                logger.info("图片线程异常但商品已完成，保留成功状态 product=%s", product_id)
            elif (row.automation_images or {}).get("generation") == generation:
                state = dict(row.automation_images)
                state.update({"queued": False, "completed": True, "running": False,
                              "failed": max(1, int(state.get("failed") or 0)),
                              "reason": (exc.message if isinstance(exc, errors.AppError)
                                         else "图片处理或草稿保存失败，请刷新核对")})
                row.automation_images = state
                row.draft_verified_revision = None
                automation_run_service.complete_image_processing(db, row)
                db.commit()
        logger.warning("后台图片处理未通过 product=%s type=%s", product_id, type(exc).__name__)
    finally:
        try:
            row = db.get(Product, product_id)
            if row is not None:
                ai = dict(row.automation_images or {})
                if ai.get("running") is True:
                    ai["running"] = False
                    row.automation_images = ai
                    db.commit()
        except Exception as clear_exc:  # noqa: BLE001 - 清理失败不能影响收尾
            db.rollback()
            logger.warning("清除 running 标记失败 product=%s：%s", product_id, clear_exc)
        db.close()
class DeleteCollectRequest(BaseModel):
    accountId: str | int | None = None
    detailIds: list[str | int] = Field(default_factory=list)
@router.post("/claim", summary="批量认领（按仓库键）；claimed=false 为撤销认领",
             dependencies=[require_permission("claim")])
def claim_batch(payload: BatchClaimRequest, db: DbSession,
    operator: OperatorDep,
    credentials: CredentialsHeader = None,
) -> dict[str, Any]:
    require_writable(db)
    account = account_service.resolve_account(db, payload.accountId, credentials)
    if not payload.keys:
        raise errors.validation("请选择要认领的商品", field="keys")
    account_id = account.id if account else None
    releasing = payload.claimed is False
    if releasing:
        results = []
        failures: list[dict[str, Any]] = []
        for key in payload.keys[:50]:
            parts = str(key).split(":")
            if len(parts) != 2:
                failures.append({"key": key, "reason": "仓库键格式应为 detailId:shopId"})
                audit_service.record(
                    db, operator=operator, action="warehouse.release", target_kind="product",
                    target_id=str(key)[:64], account_id=account_id, result="failed",
                    message="仓库键格式应为 detailId:shopId")
                continue
            try:
                results.append(collect_box_service.release(
                    db, account, detail_id=parts[0], shop_id=parts[1],
                    target_shop_id=payload.targetShopId))
            except errors.AppError as exc:
                failures.append({"key": key, "code": exc.code, "reason": exc.message})
                audit_service.record(
                    db, operator=operator, action="warehouse.release", target_kind="product",
                    target_id=str(key)[:64], account_id=account_id,
                    shop_id=parts[1], result="failed",
                    message=f"{exc.code}: {exc.message}")
            else:
                audit_service.record(
                    db, operator=operator, action="warehouse.release", target_kind="product",
                    target_id=str(key)[:64], account_id=account_id,
                    shop_id=parts[1], detail={"targetShopId": payload.targetShopId or ""})
        db.commit()
        return {
            "claimed": 0,
            "released": sum(1 for item in results if item.get("released")),
            "requested": len(payload.keys),
            "targetShopId": payload.targetShopId,
            "results": results,
            "failures": failures,
        }
    if not str(payload.targetShopId or "").strip():
        raise errors.validation("请选择认领到哪个店铺", field="targetShopId")
    parsed_keys = [str(key).split(":") for key in payload.keys[:50]]
    if (account is not None
            and len(parsed_keys) == min(len(payload.keys), 50)
            and all(len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit()
                    for parts in parsed_keys)
            and all(parts[1] != str(payload.targetShopId) for parts in parsed_keys)):
        try:
            results = collect_box_service.claim_carrier_batch(
                db, account,
                items=[(parts[0], parts[1]) for parts in parsed_keys],
                target_shop_id=payload.targetShopId,
                operator_id=operator.id)
        except errors.AppError as exc:
            db.rollback()
            failures = [{"key": key, "code": exc.code, "reason": exc.message}
                        for key in payload.keys[:50]]
            for parts, key in zip(parsed_keys, payload.keys[:50], strict=True):
                audit_service.record(
                    db, operator=operator, action="warehouse.claim", target_kind="product",
                    target_id=str(key)[:64], account_id=account_id,
                    shop_id=parts[1], result="failed",
                    message=f"{exc.code}: {exc.message}")
            db.commit()
            return {"claimed": 0, "requested": len(payload.keys),
                    "targetShopId": payload.targetShopId,
                    "results": [], "failures": failures}
        failures = []
        for key, parts, result in zip(payload.keys[:50], parsed_keys, results, strict=True):
            if result["claimed"]:
                audit_service.record(
                    db, operator=operator, action="warehouse.claim", target_kind="product",
                    target_id=str(key)[:64], account_id=account_id, shop_id=parts[1],
                    detail={"targetShopId": payload.targetShopId})
            else:
                reason = "; ".join(result.get("failures") or ["载体覆盖失败"])
                failures.append({"key": key, "reason": reason})
                audit_service.record(
                    db, operator=operator, action="warehouse.claim", target_kind="product",
                    target_id=str(key)[:64], account_id=account_id, shop_id=parts[1],
                    result="failed", message=reason)
        db.commit()
        return {"claimed": sum(1 for item in results if item["claimed"]),
                "requested": len(payload.keys), "targetShopId": payload.targetShopId,
                "results": results, "failures": failures}
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for key in payload.keys[:50]:
        parts = str(key).split(":")
        if len(parts) != 2:
            failures.append({"key": key, "reason": "仓库键格式应为 detailId:shopId"})
            audit_service.record(
                db, operator=operator, action="warehouse.claim", target_kind="product",
                target_id=str(key)[:64], account_id=account_id, result="failed",
                message="仓库键格式应为 detailId:shopId")
            continue
        try:
            results.append(collect_box_service.claim(
                db, account, detail_id=parts[0], shop_id=parts[1],
                target_shop_id=payload.targetShopId, mark_collected=True))
        except errors.AppError as exc:
            failures.append({"key": key, "code": exc.code, "reason": exc.message})
            audit_service.record(
                db, operator=operator, action="warehouse.claim", target_kind="product",
                target_id=str(key)[:64], account_id=account_id, shop_id=parts[1],
                result="failed", message=f"{exc.code}: {exc.message}")
        else:
            audit_service.record(
                db, operator=operator, action="warehouse.claim", target_kind="product",
                target_id=str(key)[:64], account_id=account_id, shop_id=parts[1],
                detail={"targetShopId": payload.targetShopId})
    db.commit()
    return {
        "claimed": sum(1 for item in results if item["claimed"]),
        "requested": len(payload.keys),
        "targetShopId": payload.targetShopId,
        "results": results,
        "failures": failures,
    }
@router.post("/delete", summary="从采集箱删除商品（如带水印的废品）",
             dependencies=[require_permission("process")])
def delete_from_collect_box(payload: DeleteCollectRequest, db: DbSession,
    operator: OperatorDep,
    credentials: CredentialsHeader = None,
) -> dict[str, Any]:
    require_writable(db)
    account = account_service.resolve_account(db, payload.accountId, credentials)
    if not payload.detailIds:
        raise errors.validation("请选择要删除的商品", field="detailIds")
    ids = [str(i) for i in payload.detailIds]
    with audit_service.guard(db, operator=operator, action="warehouse.delete",
                             target_kind="product", target_id=ids[0],
                             account_id=account.id if account else None):
        result = collect_box_service.delete(db, account, ids)
    db.commit()
    for ident in ids:
        audit_service.record(db, operator=operator, action="warehouse.delete",
                             target_kind="product", target_id=ident,
                             account_id=account.id if account else None,
                             detail={"verb": "collect_box",
                                     "batchSize": len(ids)})
    db.commit()
    return result
