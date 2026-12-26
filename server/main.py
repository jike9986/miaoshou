from __future__ import annotations
import asyncio
import contextlib
import json
import logging
import os
import socket
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from api import API_PREFIX, router
from core import errors
from core.config import get_settings
from core.constants import APP_NAME, APP_VERSION, SLOW_REQUEST_MS
from core.utils import new_request_id, redact
from db.session import init_db
logger = logging.getLogger("aohuang.api")
ALLOWED_ORIGINS = [
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "file://",
]
BOOT_SETTINGS = get_settings()
HOST = BOOT_SETTINGS.listen_host
LOG_FILE_NAME = "server.log"
LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
_HANDLER_MARK = "_aohuang_handler"
def configure_logging(level: int = logging.INFO) -> Path:
    settings = get_settings()
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = settings.logs_dir / LOG_FILE_NAME
    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATEFMT)
    root = logging.getLogger()
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    file_handler: logging.Handler | None = None
    if not any(getattr(handler, _HANDLER_MARK, False) for handler in root.handlers):
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        setattr(stream_handler, _HANDLER_MARK, "stream")
        root.addHandler(stream_handler)
        try:
            file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
            file_handler.setFormatter(formatter)
            setattr(file_handler, _HANDLER_MARK, "file")
            root.addHandler(file_handler)
        except OSError as exc:
            file_handler = None
            root.warning("无法写日志文件 %s（%s），本次只输出到控制台",
                         log_file, exc)
    else:
        for handler in root.handlers:
            if getattr(handler, _HANDLER_MARK, "") == "file":
                file_handler = handler
                break
    if file_handler is not None:
        for name in ("uvicorn", "uvicorn.access"):
            target = logging.getLogger(name)
            if not any(getattr(handler, _HANDLER_MARK, False)
                       for handler in target.handlers):
                target.addHandler(file_handler)
    return log_file
BAD_JSON_MESSAGE = "请求体不是合法 JSON"
_JSON_BODY_ERROR_TYPES = frozenset({"json_invalid", "json_decode"})
def _is_json_body_error(exc: RequestValidationError) -> bool:
    return any(str(item.get("type") or "") in _JSON_BODY_ERROR_TYPES
               for item in exc.errors() or [])
def _error_response(code: str, message: str, status: int, request_id: str,
                    details: Any = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message,
                           "details": details or {}, "requestId": request_id}},
    )
def _reconcile_once() -> dict:
    from db.session import session_scope
    from services import image_service
    with session_scope() as db:
        result = image_service.reconcile(db)
        db.commit()
        return result
def _run_due_once() -> list:
    from db.session import session_scope
    from services import schedule_service
    with session_scope() as db:
        summaries = schedule_service.run_due(db)
        db.commit()
        return summaries
async def _image_reconcile_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            result = await asyncio.to_thread(_reconcile_once)
            if result.get("ready") or result.get("failed"):
                logger.info("图片任务回收：%s", result)
        except Exception as exc:  # noqa: BLE001 - 轮询失败不能拖垮服务
            logger.exception("图片任务回收失败 type=%s：%s", type(exc).__name__, exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=20)
        except asyncio.TimeoutError:  # noqa: UP041
            continue
def _cleanup_temp_once() -> dict:
    from db.session import session_scope
    from services import image_upload
    apply = os.environ.get("AOHUANG_IMAGE_CLEANUP_APPLY", "").strip() == "1"
    with session_scope() as db:
        referenced = image_upload.referenced_temp_names(db)
        return image_upload.cleanup_auto_temp(
            days=image_upload.AUTO_TEMP_RETENTION_DAYS,
            referenced=referenced,
            dry_run=not apply)
async def _image_cleanup_loop(stop: asyncio.Event) -> None:
    from services import image_upload
    logger.info("临时图床清理已启动：每天一次，保留 %s 天",
                image_upload.AUTO_TEMP_RETENTION_DAYS)
    while not stop.is_set():
        try:
            report = await asyncio.to_thread(_cleanup_temp_once)
            if report.get("deleted") or report.get("skippedReferenced"):
                logger.info("临时图床清理：删除 %s 张（%.1f MB），"
                            "保留 %s 张，因仍被引用跳过 %s 张",
                            report.get("deleted"), report.get("freedBytes", 0) / 1048576,
                            report.get("kept"), report.get("skippedReferenced"))
            elif report.get("error"):
                logger.warning("临时图床清理跳过：%s", report["error"])
        except Exception as exc:  # noqa: BLE001 - 清理失败不能拖垮服务
            logger.exception("临时图床清理失败 type=%s：%s", type(exc).__name__, exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=24 * 3600)
        except asyncio.TimeoutError:  # noqa: UP041
            continue
async def _schedule_loop(stop: asyncio.Event) -> None:
    from services import schedule_service
    logger.info("定时发布扫描已启动，间隔 60s")
    while not stop.is_set():
        try:
            schedule_service.mark_scheduler_tick()
            summaries = await asyncio.to_thread(_run_due_once)
            if summaries:
                logger.info("定时发布执行：%s", summaries)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - 扫描失败不能拖垮服务
            logger.exception("定时发布扫描失败 type=%s：%s", type(exc).__name__, exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
        except asyncio.TimeoutError:  # noqa: UP041
            continue
def shared_mode_warning(settings_obj=None) -> str:
    settings_obj = settings_obj or get_settings()
    host = settings_obj.listen_host
    if host in ("127.0.0.1", "localhost", "::1"):
        return ""
    source = ("AOHUANG_SHARED_MODE=1" if settings_obj.shared_mode
              else "AOHUANG_BIND_HOST")
    return (
        "共享模式已开启：后端已对所有网卡开放，请确认局域网可信 + 每个人有自己的操作员 token"
        f"（监听 {host}:{int(settings_obj.api_port)}，来源 {source}）。"
        "同一网络内任何人只要拿到 token 就能改仓库和发布商品；"
        "如果只是自己用，请把 AOHUANG_SHARED_MODE 关掉。"
    )
@asynccontextmanager
async def lifespan(_app: FastAPI):
    log_file = configure_logging()
    settings = get_settings()
    settings.ensure_dirs()
    init_db()
    from services.claim_job_service import recover_interrupted_on_startup
    recover_interrupted_on_startup()
    from db.session import SessionLocal
    from services.automation_run_service import (
        recover_abandoned_queued_items,
        recover_interrupted_runs_on_startup,
    )
    from services.operator_service import migrate_legacy_tokens
    with SessionLocal() as db:
        recover_interrupted_runs_on_startup(db)
        db.commit()
    with SessionLocal() as db:
        recover_abandoned_queued_items(db)
        db.commit()
    with SessionLocal() as db:
        migrate_legacy_tokens(db)
        db.commit()
    _seed_words()
    settings.local_secret()
    notice = shared_mode_warning(settings)
    if notice:
        logger.warning(notice)
    logger.info("后端启动完成 data_dir=%s log_file=%s token_file=%s",
                settings.data_dir, log_file, settings.secret_path)
    import concurrent.futures as _futures
    _loop = asyncio.get_running_loop()
    _loop.set_default_executor(
        _futures.ThreadPoolExecutor(max_workers=40, thread_name_prefix="dsh-io")
    )
    stop = asyncio.Event()
    try:
        from api.collect_box import _resume_stuck_image_jobs
        resumed = await asyncio.to_thread(_resume_stuck_image_jobs)
        if resumed:
            logger.info("启动恢复：重新拉起 %d 个卡住的图片任务 %s",
                        len(resumed), resumed)
    except Exception:
        logger.exception("启动恢复图片任务失败")
    worker = asyncio.create_task(_image_reconcile_loop(stop))
    scheduler = asyncio.create_task(_schedule_loop(stop))
    cleaner = asyncio.create_task(_image_cleanup_loop(stop))
    def _report_loop(task: asyncio.Task, name: str) -> None:
        if task.cancelled() or stop.is_set():
            return
        exc = task.exception()
        if exc is None:
            logger.error("后台循环意外结束：%s（无异常退出，检查循环条件）", name)
            return
        logger.error("后台循环意外结束：%s exception=%r", name, exc, exc_info=exc)
    for task, label in ((worker, "图片任务回收"), (scheduler, "定时发布扫描"),
                        (cleaner, "临时图床清理")):
        task.add_done_callback(lambda done, name=label: _report_loop(done, name))
    try:
        yield
    finally:
        stop.set()
        worker.cancel()
        scheduler.cancel()
        cleaner.cancel()
        for task in (worker, scheduler, cleaner):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        logger.info("后端关闭")
def _seed_words() -> None:
    from db.session import session_scope
    from services import word_service
    try:
        with session_scope() as db:
            word_service.seed(db)
            db.commit()
    except Exception as exc:  # noqa: BLE001 - 种子失败不应阻塞启动
        logger.warning("写入内置违规词失败：%s", exc)
settings = get_settings()
app = FastAPI(
    title=f"{APP_NAME} API",
    version=APP_VERSION,
    docs_url="/api/docs" if settings.dev else None,
    redoc_url=None,
    openapi_url="/api/openapi.json" if settings.dev else None,
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"^(file://.*|http://(127\.0\.0\.1|localhost):\d+)$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-Id"],
)
@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = request.headers.get("X-Request-Id") or new_request_id()
    request.state.request_id = request_id
    started = time.perf_counter()
    try:
        limit = get_settings().max_body_bytes
        declared = request.headers.get("content-length")
        if limit > 0 and declared:
            try:
                too_big = int(declared) > limit
            except ValueError:
                raise errors.validation("请求长度不正确", field="Content-Length") from None
            if too_big:
                logger.warning("请求体超限 requestId=%s path=%s declared=%s limit=%s",
                               request_id, request.url.path, declared, limit)
                response = _error_response(
                    errors.VALIDATION_ERROR,
                    f"请求体过大：上限 {limit // (1024 * 1024)} MB",
                    413, request_id,
                    {"declaredBytes": int(declared), "limitBytes": limit})
                response.headers["X-Request-Id"] = request_id
                return response
        response = await call_next(request)
    except errors.AppError as exc:
        response = _error_response(exc.code, exc.message, exc.status, request_id,
                                   exc.details)
    except RequestValidationError as exc:
        if _is_json_body_error(exc):
            logger.warning("请求体不是合法 JSON requestId=%s path=%s",
                           request_id, request.url.path)
            response = _error_response(errors.BAD_JSON, BAD_JSON_MESSAGE, 400,
                                       request_id,
                                       {"errors": _validation_details(exc)})
        else:
            response = _error_response(
                errors.VALIDATION_ERROR, _validation_message(exc), 400, request_id,
                {"errors": _validation_details(exc)})
    except json.JSONDecodeError as exc:
        logger.warning("请求体不是合法 JSON requestId=%s path=%s err=%s",
                       request_id, request.url.path, exc)
        response = _error_response(errors.BAD_JSON, BAD_JSON_MESSAGE, 400, request_id)
    except StarletteHTTPException as exc:
        code = {404: errors.NOT_FOUND, 405: errors.VALIDATION_ERROR,
                403: errors.FORBIDDEN_ORIGIN}.get(exc.status_code, errors.INTERNAL_ERROR)
        response = _error_response(code, str(exc.detail or "请求失败"),
                                   exc.status_code, request_id)
    except Exception as exc:  # noqa: BLE001 - 兜底，响应不含堆栈
        logger.exception("未捕获异常 type=%s requestId=%s path=%s",
                         type(exc).__name__, request_id, request.url.path)
        response = _error_response(
            errors.INTERNAL_ERROR,
            "服务器内部错误，请把 requestId 反馈给开发者",
            500, request_id)
    response.headers["X-Request-Id"] = request_id
    elapsed = (time.perf_counter() - started) * 1000
    if elapsed > SLOW_REQUEST_MS:
        logger.info("慢请求 %s %s %.0fms requestId=%s", request.method,
                    request.url.path, elapsed, request_id)
    return response
def _validation_message(exc: RequestValidationError) -> str:
    first = (exc.errors() or [{}])[0]
    loc = ".".join(str(part) for part in (first.get("loc") or []) if part not in ("body", "query"))
    message = str(first.get("msg") or "参数不合法")
    return f"参数校验失败：{loc} {message}".strip()
def _validation_details(exc: RequestValidationError) -> list[dict[str, Any]]:
    rows = []
    for item in exc.errors() or []:
        rows.append({
            "field": ".".join(str(part) for part in (item.get("loc") or [])
                              if part not in ("body", "query")),
            "message": redact(str(item.get("msg") or "")),
            "type": item.get("type"),
        })
    return rows
def _validation_field(exc: RequestValidationError) -> str:
    first = (exc.errors() or [{}])[0]
    return ".".join(str(part) for part in (first.get("loc") or [])
                    if part not in ("body", "query"))
@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request,
                                   exc: RequestValidationError) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "") or new_request_id()
    if _is_json_body_error(exc):
        logger.warning("请求体不是合法 JSON requestId=%s path=%s",
                       request_id, request.url.path)
        return _error_response(errors.BAD_JSON, BAD_JSON_MESSAGE, 400, request_id,
                               {"errors": _validation_details(exc)})
    return _error_response(errors.VALIDATION_ERROR, _validation_message(exc), 400,
                           request_id, {"errors": _validation_details(exc),
                                        "field": _validation_field(exc)})
@app.exception_handler(errors.AppError)
async def app_error_handler(request: Request, exc: errors.AppError) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "") or new_request_id()
    response = _error_response(exc.code, exc.message, exc.status, request_id, exc.details)
    if exc.code == errors.RATE_LIMITED:
        response.headers["Retry-After"] = str(
            max(1, int((exc.details or {}).get("retryAfterSeconds", 1)))
        )
    return response
@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "") or new_request_id()
    code = {404: errors.NOT_FOUND, 405: errors.VALIDATION_ERROR}.get(
        exc.status_code, errors.INTERNAL_ERROR)
    return _error_response(code, str(exc.detail or "请求失败"), exc.status_code, request_id)
app.include_router(router, prefix=API_PREFIX)
@app.get("/api/system/health", tags=["系统"], summary="健康检查（Electron 探活别名）")
def health_alias() -> dict[str, Any]:
    from db.session import SessionLocal
    from services import system_service
    db = SessionLocal()
    try:
        state = system_service.db_state(db)
    finally:
        db.close()
    return system_service.health(db_ok=state == "ok", db_state=state)
@app.get("/", include_in_schema=False)
def root() -> dict[str, Any]:
    return {
        "name": APP_NAME,
        "version": APP_VERSION,
        "api": API_PREFIX,
        "health": "/api/system/health",
        "docs": "/api/docs" if get_settings().dev else None,
    }
def log_path() -> Path:
    return get_settings().logs_dir / LOG_FILE_NAME
def _port_available(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True
def pick_port(host: str = "") -> int:
    settings = get_settings()
    target = host or settings.listen_host
    first = int(settings.api_port)
    last = max(int(settings.api_port_max), first)
    for port in range(first, last + 1):
        if _port_available(target, port):
            if port != first:
                logger.warning("端口 %s 已被占用，改用 %s（探测范围 %s–%s）",
                               first, port, first, last)
            return port
        logger.warning("端口 %s 已被占用，继续探测下一个", port)
    logger.error("端口 %s–%s 全部被占用，后端无法启动：请释放其中一个端口后重试",
                 first, last)
    raise SystemExit(2)
def run() -> None:
    log_file = configure_logging()
    settings = get_settings()
    settings.ensure_dirs()
    host = settings.listen_host
    notice = shared_mode_warning(settings)
    if notice:
        logger.warning(notice)
    port = pick_port(host)
    logger.info("后端监听 host=%s port=%s（探测范围 %s–%s）data_dir=%s log_file=%s",
                host, port, settings.api_port, settings.api_port_max,
                settings.data_dir, log_file)
    import uvicorn
    uvicorn.run(app, host=host, port=port, log_level="info")
if __name__ == "__main__":
    run()
