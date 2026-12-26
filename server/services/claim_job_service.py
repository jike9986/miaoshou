from __future__ import annotations
import logging
import os
import re
import threading
import time
from typing import Any
from sqlalchemy.orm import Session
from core import errors
from core.locks import hold_for_session
from core.utils import new_batch_id, now_ts
from db.session import SessionLocal
from models.automation_run import AutomationRun, AutomationRunItem
from models.account import Account
from models.batch import Batch, BatchItem
from models.operator import Operator
from models.product import Product
from services import (
    account_service,
    batch_service,
    operator_service,
    publish_service,
)
logger = logging.getLogger(__name__)
KIND = "warehouse_claim"
VISIBLE_KINDS = (KIND, "publish_job")
MAX_ITEMS = 5000
STALE_JOB_SECONDS = 30 * 60
BUSY_WAIT_STEP_SECONDS = 10
BUSY_WAIT_MAX_SECONDS = 10 * 60
ACCOUNT_QUEUE_STEP_SECONDS = 5
ACCOUNT_QUEUE_MAX_SECONDS = 2 * 60 * 60
_PAUSE_LOCK = threading.Lock()
_PAUSE_EVENTS: dict[str, threading.Event] = {}
def pause_event(batch_id: str) -> threading.Event:
    with _PAUSE_LOCK:
        event = _PAUSE_EVENTS.get(batch_id)
        if event is None:
            event = threading.Event()
            _PAUSE_EVENTS[batch_id] = event
        return event
def request_pause(batch_id: str) -> None:
    pause_event(batch_id).set()
def clear_pause(batch_id: str) -> None:
    with _PAUSE_LOCK:
        event = _PAUSE_EVENTS.pop(batch_id, None)
    if event is not None:
        event.clear()
def pause_job(db: Session, batch_id: str, account_id: int,
              operator: Operator | None = None) -> Batch:
    batch = get(db, batch_id, account_id, operator)
    if (batch.settings or {}).get("kind") != KIND:
        raise errors.validation("只有认领任务可以暂停", field="batchId")
    if batch.status not in {"pending", "running"}:
        raise errors.validation("这个任务已经结束，不需要暂停", field="batchId")
    request_pause(batch_id)
    batch.settings = {**(batch.settings or {}), "progress": {
        **((batch.settings or {}).get("progress") or {}),
        "stage": "pausing"}}
    batch.updated_at = now_ts()
    db.flush()
    return batch
def _is_permanent_error(exc: BaseException) -> bool:
    if not isinstance(exc, errors.AppError):
        return False
    details = getattr(exc, "details", None) or {}
    if not isinstance(details, dict):
        return False
    return bool(details.get("permanent") or details.get("accountReauth"))
def _permanent_error_record(exc: BaseException) -> dict[str, Any]:
    details = getattr(exc, "details", None) or {}
    message = str(getattr(exc, "message", "") or exc or "").strip()
    upstream = str(details.get("upstream") or "") if isinstance(details, dict) else ""
    code = ""
    match = re.search(r"\[([^\]]+)\]", upstream or message)
    if match:
        code = match.group(1)
    channel = ""
    text = f"{message} {upstream}"
    for marker, name in (("阿里1688", "阿里1688"), ("1688", "阿里1688"),
                         ("淘宝", "淘宝/天猫"), ("天猫", "淘宝/天猫"),
                         ("拼多多", "拼多多"), ("抖店", "抖店"), ("TikTok", "TikTok")):
        if marker in text:
            channel = name
            break
    action = ""
    if isinstance(details, dict) and str(details.get("action") or "").strip():
        action = str(details["action"]).strip()
    elif channel:
        action = f"用这个妙手账号登录妙手后台，授权/绑定「{channel}」采集源，然后重新认领。"
    else:
        action = "到妙手后台确认该账号的采集源授权与应用状态，处理完再重新认领。"
    return {"kind": "permanent",
            "code": code or "authorization",
            "message": message or "妙手拒绝了该账号的授权",
            "action": action,
            "channel": channel,
            "needAuth": True,
            "upstream": upstream[:300],
            "at": now_ts()}
def _ensure_failure_reason(db: Session, batch: Batch, batch_id: str) -> None:
    try:
        items = batch_service.items_of(db, batch_id)
    except Exception:  # noqa: BLE001 - 收尾逻辑不能反过来把批次搞崩
        return
    failed = [item for item in items if item.status == "failed"]
    if not failed:
        return
    errors_log = list(batch.errors or [])
    has_permanent = any(isinstance(row, dict) and row.get("kind") == "permanent"
                        for row in errors_log)
    has_reason = any(isinstance(row, dict) and str(row.get("kind") or "") == "failure"
                     for row in errors_log)
    if has_permanent or has_reason:
        return
    sample = next((str(item.message or "").strip() for item in failed
                   if str(item.message or "").strip()), "")
    if not sample:
        sample = "认领失败，妙手没有给出单件原因；请展开明细或到采集箱核对。"
    errors_log.append({"kind": "failure",
                       "code": "claim_failed",
                       "message": sample[:500],
                       "failedCount": len(failed),
                       "action": "展开明细看每一件的原因；同一原因反复出现时，"
                                 "按提示去妙手后台处理后重新认领。",
                       "needAuth": False,
                       "at": now_ts()})
    batch.errors = errors_log
def _is_busy_conflict(exc: BaseException) -> bool:
    return (isinstance(exc, errors.AppError)
            and str(getattr(exc, "code", "") or "") == errors.CONFLICT_BUSY)
UPSTREAM_RETRY_BACKOFF = (2.0, 4.0, 8.0)
def _is_upstream_transient(exc: BaseException) -> bool:
    if not isinstance(exc, errors.AppError):
        return False
    code = str(getattr(exc, "code", "") or "")
    if code in (errors.UPSTREAM_TIMEOUT, errors.UPSTREAM_RATE_LIMIT):
        return True
    if code == errors.UPSTREAM_ERROR:
        text = str(getattr(exc, "message", "") or exc).casefold()
        return any(word in text for word in
                   ("超时", "timeout", "timed out", "502", "503", "504",
                    "unreachable", "连不上", "响应超时",
                    "remoteprotocol", "readerror", "connecterror", "connection",
                    "断开", "连接被重置", "协议错误"))
    return False
COPY_BATCH_SIZE = 100
def create(db: Session, body: dict[str, Any], account_id: int, operator_id: int | None) -> Batch:
    if body.get("confirm") is not True:
        raise errors.validation("请确认认领", field="confirm")
    if not str(body.get("shopId") or "").strip():
        raise errors.validation("请选择目标店铺", field="shopId")
    from services import account_service as _accounts
    account = db.get(Account, account_id)
    if account is not None:
        known_shops = _accounts.cached_shops(account)
        if known_shops and not any(
                str(row.get("shopId")) == str(body["shopId"]) for row in known_shops):
            raise errors.validation(
                f"店铺 {body['shopId']} 不在账号「{account.name}」下，"
                "请重新选择店铺", field="shopId")
    items = body.get("items") or []
    ids = [str(item.get("warehouseId") or "").strip() for item in items]
    if not ids or any(not value.isdigit() for value in ids):
        raise errors.validation("请选择仓库商品", field="items")
    if len(ids) > MAX_ITEMS or len(set(ids)) != len(ids):
        raise errors.validation("商品重复或数量超过 5000 件", field="items")
    operator = operator_service.get(db, operator_id) if operator_id is not None else None
    _validate_member_items(db, ids, operator, account_id)
    hold_for_session(db, [f"claim-create:{account_id}:{operator_id}"], blocking=False,
                     busy_message="认领任务正在创建，请稍后查看批次")
    reap_stale(db, account_id=account_id)
    active = db.query(Batch).filter(
        Batch.account_id == account_id, Batch.operator_id == operator_id,
        Batch.shop_id == str(body["shopId"]),
        Batch.status.in_(["pending", "running"])).all()
    for previous in active:
        if ((previous.settings or {}).get("kind") == KIND
                and set(ids).intersection(str(value) for value in previous.detail_ids or [])):
            raise errors.busy("这些商品已有认领任务，请在批次中查看进度", batchId=previous.id)
    batch = Batch(id=new_batch_id("clm"), status="pending", account_id=account_id,
                  shop_id=str(body["shopId"]), detail_ids=ids, current_index=0,
                  settings={"kind": KIND, "request": body}, results=[], errors=[],
                  operator_id=operator_id)
    db.add(batch)
    db.flush()
    db.add_all([BatchItem(batch_id=batch.id, detail_id=value, status="pending") for value in ids])
    db.flush()
    return batch
def _mark_item_carrier(item: "BatchItem", detail_id: int) -> None:
    if item is None:
        return
    item.carrier_id = int(detail_id)
    item.carrier_stage = "built"
def _item_carrier_candidates(db: Any, batch_id: str) -> dict[int, list[int]]:
    from models.batch import BatchItem as _Item
    rows = (db.query(_Item)
            .filter(_Item.batch_id == batch_id, _Item.carrier_id.isnot(None))
            .all())
    out: dict[int, list[int]] = {}
    for row in rows:
        if row.carrier_id:
            out.setdefault(int(row.carrier_id), [])
    return out
def _mark_items_covered(db: Any, item_ids: list[int], succeeded: set, chunk: list) -> None:
    from models.batch import BatchItem as _Item
    if not item_ids or not succeeded:
        return
    try:
        for offset, raw in enumerate(chunk):
            if offset >= len(item_ids):
                break
            key = str(raw.get("warehouseId") or raw.get("id") or "")
            if key not in succeeded and offset not in succeeded:
                continue
            row = db.get(_Item, item_ids[offset])
            if row is not None:
                row.carrier_stage = "covered"
        db.flush()
    except Exception:  # noqa: BLE001 - 记账失败不能拖垮主流程
        logger.warning("标记覆盖状态失败 items=%s", item_ids, exc_info=True)
def continue_job(db: Session, batch_id: str, account_id: int,
                 operator: Operator | None = None) -> Batch:
    source = get(db, batch_id, account_id, operator)
    if (source.settings or {}).get("kind") != KIND:
        raise errors.validation("只有认领任务可以继续", field="batchId")
    if source.status in {"pending", "running"}:
        raise errors.busy("这个任务还在跑，等它结束再继续", batchId=batch_id)
    items = batch_service.items_of(db, batch_id)
    resumable = [item for item in items
                 if item.status in {"pending", "running", "failed"}]
    pending_ids = [str(item.detail_id) for item in resumable]
    if not pending_ids:
        raise errors.validation(
            "没有可继续的商品：全部都已经成功了", field="batchId")
    reuse = {str(item.detail_id): int(item.carrier_id)
             for item in resumable if item.carrier_id}
    body = {
        "confirm": True,
        "claimOnly": True,
        "shopId": source.shop_id,
        "items": [{"warehouseId": value} for value in pending_ids],
        "reuseCarriers": reuse,
    }
    created = create(db, body, account_id, source.operator_id)
    if reuse:
        by_detail = {str(item.detail_id): item
                     for item in batch_service.items_of(db, created.id)}
        for detail, carrier in reuse.items():
            row = by_detail.get(detail)
            if row is not None:
                row.carrier_id = carrier
                row.carrier_stage = "built"
        db.commit()
    return created
def reap_stale(db: Session, *, account_id: int | None = None) -> int:
    cutoff = now_ts() - STALE_JOB_SECONDS
    query = db.query(Batch).filter(Batch.status.in_(["pending", "running"]))
    if account_id is not None:
        query = query.filter(Batch.account_id == account_id)
    reaped = 0
    for batch in query.all():
        if (batch.settings or {}).get("kind") != KIND:
            continue
        touched = float(batch.updated_at or batch.created_at or 0)
        if touched >= cutoff:
            continue
        for item in batch_service.items_of(db, batch.id):
            if item.status in {"pending", "running"}:
                item.status = "failed"
                item.message = "任务长时间没有进展，已判定中断，可以重新认领"
        batch.status = "failed"
        batch.errors = [*(batch.errors or []),
                        "任务长时间没有进展，已判定中断"]
        batch.finished_at = now_ts()
        batch.updated_at = now_ts()
        reaped += 1
    if reaped:
        db.commit()
        logger.warning("回收了 %d 个卡死的认领批次", reaped)
    return reaped
def _validate_member_items(db: Session, warehouse_ids: list[str],
                           operator: Operator | None, account_id: int) -> None:
    if operator is None or operator_service.role_of(operator) != operator_service.ROLE_MEMBER:
        return
    if not account_service.has_account_access(db, account_id, operator.id):
        raise errors.AppError(errors.FORBIDDEN,
                              "无权访问该妙手账号", status=403)
    from services import group_access
    from services.warehouse_service import active_query
    restricted_rows = (db.query(Product.group_id)
                       .filter(Product.id.in_([int(v) for v in warehouse_ids
                                               if str(v).isdigit()]),
                               Product.group_id.isnot(None))
                       .distinct().all())
    group_access.guard_products(db, operator, [row[0] for row in restricted_rows],
                                action="导入采集箱")
    for start in range(0, len(warehouse_ids), COPY_BATCH_SIZE):
        id_chunk = warehouse_ids[start:start + COPY_BATCH_SIZE]
        product_ids = [int(ident) for ident in id_chunk]
        products = {
            str(product.id): product
            for product in active_query(db).filter(Product.id.in_(product_ids)).all()
        }
        missing = next((ident for ident in id_chunk if ident not in products), None)
        if missing is not None:
            raise errors.not_found(f"仓库里没有商品 {missing}", id=missing)
        owned_automation_results = {
            int(row[0]) for row in db.query(AutomationRunItem.product_id)
            .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
            .filter(AutomationRunItem.product_id.in_(product_ids),
                    AutomationRun.owner_operator_id == operator.id)
            .all()
        }
        for ident in id_chunk:
            product = products[ident]
            if product.automation_result:
                if (product.id in owned_automation_results
                        and product.account_id is not None
                        and account_service.has_account_access(
                            db, product.account_id, operator.id)):
                    continue
                raise errors.AppError(
                    errors.FORBIDDEN,
                    "无权访问其他学员的自动化处理结果", status=403,
                    details={"warehouseId": ident},
                )
def _is_global_operator(operator: Operator | None) -> bool:
    return (operator is None
            or operator_service.role_of(operator) in {
                operator_service.ROLE_ADMIN, operator_service.ROLE_TEACHER})
def _assert_job_owner(batch: Batch, operator: Operator | None) -> None:
    if not _is_global_operator(operator) and batch.operator_id != operator.id:
        raise errors.not_found("任务不存在", batchId=batch.id)
def _claim_chunk_outcome(result: Any, chunk: list[dict[str, Any]]) -> tuple[
        set[str], dict[str, str], bool]:
    if not isinstance(result, dict):
        return set(), {}, False
    claimed = result.get("claimedWarehouseIds")
    if not isinstance(claimed, list):
        return set(), {}, False
    expected = [str(item.get("warehouseId") or "").strip() for item in chunk]
    expected_set = set(expected)
    succeeded = {str(value) for value in claimed if str(value) in expected_set}
    if (len(succeeded) != len(claimed)
            or any(str(value) not in expected_set for value in claimed)):
        return succeeded, {}, False
    missing = expected_set - succeeded
    messages: dict[str, str] = {}
    failures = result.get("failures")
    if isinstance(failures, str):
        failures = [failures] if failures else []
    if not isinstance(failures, list):
        return succeeded, messages, not missing and not failures
    if not missing:
        return succeeded, messages, not failures
    if not failures:
        return succeeded, messages, False
    has_failure_identity = False
    has_unmapped_failure = False
    for failure in failures:
        if isinstance(failure, dict):
            reason = str(failure.get("reason") or failure.get("message")
                         or failure.get("error") or "").strip()
            stage = str(failure.get("stage") or "").strip().lower()
            warehouse_id = str(failure.get("warehouseId") or "").strip()
            source_index = failure.get("sourceIndex")
            if source_index is not None:
                if isinstance(source_index, bool) or not isinstance(source_index, int):
                    return succeeded, messages, False
                try:
                    index = int(source_index)
                except (TypeError, ValueError):
                    return succeeded, messages, False
                if index < 0 or index >= len(expected):
                    return succeeded, messages, False
                indexed_id = expected[index]
                if warehouse_id and warehouse_id != indexed_id:
                    return succeeded, messages, False
                warehouse_id = warehouse_id or indexed_id
            has_failure_identity = (
                has_failure_identity or bool(warehouse_id) or source_index is not None)
            if not reason:
                return succeeded, messages, False
            if warehouse_id in succeeded:
                return succeeded, messages, False
            uncertain = (failure.get("certain") is False
                         or stage in {"collect_box_verify",
                                      "claim_result_unknown", "upstream_unknown"}
                         or any(marker in reason for marker in (
                             "结果未知", "尚未确认", "勿重复操作", "先检查采集箱")))
            if warehouse_id:
                if warehouse_id not in missing:
                    return succeeded, messages, False
                message = reason[:500]
                if uncertain:
                    message = f"结果未知，请先核对采集箱：{message}"[:500]
                if warehouse_id in messages and messages[warehouse_id] != message:
                    return succeeded, messages, False
                messages[warehouse_id] = message
            else:
                has_unmapped_failure = True
        elif not str(failure or "").strip():
            return succeeded, messages, False
        else:
            has_unmapped_failure = True
    if missing == messages.keys():
        return succeeded, messages, not has_unmapped_failure
    if not has_failure_identity and len(missing) == 1 and len(failures) == 1:
        only = failures[0]
        legacy_reasons = [
            str(value.get("reason") or value.get("message") or value.get("error") or "").strip()
            if isinstance(value, dict) else str(value or "").strip()
            for value in failures
        ]
        legacy_reasons = [reason for reason in legacy_reasons if reason]
        if legacy_reasons:
            message = legacy_reasons[0][:500]
            uncertain = isinstance(only, dict) and (
                only.get("certain") is False
                or str(only.get("stage") or "").strip().lower() in {
                    "collect_box_verify", "claim_result_unknown", "upstream_unknown"}
                or any(marker in message for marker in (
                    "结果未知", "尚未确认", "勿重复操作", "先检查采集箱")))
            if uncertain:
                message = f"结果未知，请先核对采集箱：{message}"[:500]
            return succeeded, {next(iter(missing)): message}, True
    return succeeded, messages, False
def get(db: Session, batch_id: str, account_id: int,
        operator: Operator | None = None) -> Batch:
    batch = batch_service.get(db, batch_id)
    if (batch.account_id != account_id
            or (batch.settings or {}).get("kind") not in VISIBLE_KINDS):
        raise errors.not_found("任务不存在", batchId=batch_id)
    _assert_job_owner(batch, operator)
    return batch
def _decorate_names(db: Session, items: list[dict[str, Any]]) -> None:
    from core.constants import SITE_NAMES
    from models.account import Account
    from models.shop import Shop
    accounts = {str(row.id): (row.name or "") for row in db.query(Account).all()}
    shops = {(str(row.account_id), str(row.shop_id)):
             (row.name or "",
              SITE_NAMES.get(str(row.site or "").upper(), "") or (row.site_name or ""))
             for row in db.query(Shop).all()}
    for item in items:
        account_id = str(item.get("accountId") or "")
        item["accountName"] = accounts.get(account_id, "")
        names: list[str] = []
        sites: dict[str, str] = {}
        for raw in str(item.get("shopId") or "").split(","):
            shop_id = raw.strip()
            if not shop_id:
                continue
            name, country = shops.get((account_id, shop_id), ("", ""))
            names.append(name or shop_id)
            if country and shop_id:
                sites[shop_id] = country
        item["shopNames"] = names
        item["shopSiteNames"] = sites
def list_jobs(db: Session, account_id: int | None, limit: int,
              operator: Operator | None = None) -> dict[str, Any]:
    query = db.query(Batch)
    if account_id is not None:
        query = query.filter(Batch.account_id == account_id)
    if not _is_global_operator(operator):
        query = query.filter(Batch.operator_id == operator.id)
    rows = query.order_by(Batch.created_at.desc()).all()
    jobs = [row for row in rows if (row.settings or {}).get("kind") in VISIBLE_KINDS]
    items = [batch_service.serialize(row) for row in jobs[:limit]]
    _decorate_names(db, items)
    return {"items": items, "total": len(jobs)}
def recover_interrupted_on_startup() -> int:
    if os.getenv("AOHUANG_CLAIM_RECOVER_SINGLE_WORKER", "1") == "0":
        return 0
    count = 0
    db = SessionLocal()
    try:
        for batch in db.query(Batch).filter(Batch.status.in_(["pending", "running"])).all():
            kind = (batch.settings or {}).get("kind")
            if kind not in VISIBLE_KINDS:
                continue
            is_publish = kind == "publish_job"
            interrupted = ("服务中断，发布结果未知，请先到妙手核对后再重试"
                           if is_publish else
                           "服务中断，认领结果未知，请先到采集箱核对")
            for item in batch_service.items_of(db, batch.id):
                if item.status != "running":
                    continue
                item.status = "failed"
                item.message = interrupted
                if not is_publish:
                    batch.results = [*(batch.results or []),
                                     {"detailId": item.detail_id,
                                      "status": "failed", "message": item.message,
                                      "at": now_ts()}]
                    batch.current_index = int(batch.current_index or 0) + 1
            batch.status = "failed"
            batch.errors = [*(batch.errors or []), interrupted]
            batch.settings = {**(batch.settings or {}), "progress": {
                **((batch.settings or {}).get("progress") or {}),
                "stage": "failed",
                "interrupted": True}}
            batch.finished_at = now_ts()
            batch.updated_at = now_ts()
            count += 1
        db.commit()
        return count
    finally:
        db.close()
def delete(db: Session, batch_id: str, account_id: int,
           operator: Operator | None = None) -> dict[str, Any]:
    batch = get(db, batch_id, account_id, operator)
    if batch.status in {"pending", "running"}:
        raise errors.busy("任务还在跑，等它结束再删", batchId=batch.id)
    db.query(BatchItem).filter(BatchItem.batch_id == batch.id).delete(
        synchronize_session=False)
    db.delete(batch)
    db.flush()
    return {"deleted": 1, "batchId": batch_id}
def run(batch_id: str) -> None:
    db = SessionLocal()
    pause_flag = pause_event(batch_id)
    try:
        batch = batch_service.get(db, batch_id)
        if (batch.settings or {}).get("kind") != KIND:
            return
        account_lock = f"claim-job-account:{batch.account_id}"
        wait_started = time.monotonic()
        queued_notified = False
        while True:
            if pause_flag.is_set():
                db.rollback()
                db.expire_all()
                waiting = batch_service.get(db, batch_id)
                if waiting.status in {"pending", "running"}:
                    waiting.status = "paused"
                    waiting.finished_at = now_ts()
                    waiting.updated_at = now_ts()
                    waiting.settings = {**(waiting.settings or {}), "progress": {
                        **((waiting.settings or {}).get("progress") or {}),
                        "stage": "paused"}}
                    db.commit()
                logger.info("Claim job %s 在排队阶段被暂停", batch_id)
                return
            try:
                hold_for_session(db, [account_lock], blocking=False)
                break
            except errors.AppError as exc:
                if str(getattr(exc, "code", "") or "") != errors.CONFLICT_BUSY:
                    raise
                waited = time.monotonic() - wait_started
                if waited > ACCOUNT_QUEUE_MAX_SECONDS:
                    raise errors.busy(
                        f"同一妙手账号已有任务在运行超过 {int(waited)} 秒，"
                        f"本任务排队超时，请稍后重试",
                        batchId=batch_id) from None
                if not queued_notified:
                    logger.info("Claim job %s 排在账号 %s 已有任务之后（排队中）",
                                batch_id, batch.account_id)
                    queued_notified = True
                db.rollback()
                db.expire_all()
                batch = batch_service.get(db, batch_id)
                batch.settings = {**(batch.settings or {}), "progress": {
                    **((batch.settings or {}).get("progress") or {}),
                    "stage": "queued_wait",
                    "waitSeconds": int(waited),
                    "reason": "同一妙手账号已有任务在运行，排队等待"}}
                batch.updated_at = now_ts()
                db.commit()
                time.sleep(ACCOUNT_QUEUE_STEP_SECONDS)
        started = db.query(Batch).filter(
            Batch.id == batch_id, Batch.status == "pending").update(
                {Batch.status: "running"}, synchronize_session=False)
        db.commit()
        if started != 1:
            return
        db.refresh(batch)
        body = dict((batch.settings or {}).get("request") or {})
        source_items = body.get("items") or []
        reuse_map: dict[str, int] = {
            str(k): int(v)
            for k, v in (body.get("reuseCarriers") or {}).items() if v}
        item_ids = [item.id for item in batch_service.items_of(db, batch_id)]
        category_trees: dict[str, Any] = {}
        waited = 0
        busy_deadline: float | None = None
        start = 0
        paused_stop = False
        upstream_retries = 0
        while start < len(source_items):
            if pause_flag.is_set():
                paused_stop = True
                break
            chunk = source_items[start:start + COPY_BATCH_SIZE]
            chunk_ids = item_ids[start:start + len(chunk)]
            for item_id in chunk_ids:
                item = db.get(BatchItem, item_id)
                item.status = "running"
                item.attempt += 1
            progress = {"stage": "copying", "offset": start,
                        "total": len(source_items), "groupSize": len(chunk),
                        "processed": 0, "verified": 0, "failed": 0,
                        "created": 0,
                        "groupStartedAt": now_ts()}
            batch.settings = {**(batch.settings or {}), "progress": progress}
            batch.updated_at = now_ts()
            db.commit()
            body["items"] = chunk
            body["accountId"] = str(batch.account_id)
            body["batchId"] = batch.id
            body["forceRebuild"] = True
            body["claimOnly"] = True
            def report(event: dict[str, Any], _progress: dict[str, Any] = progress) -> None:
                if db.get_bind().dialect.name == "sqlite":
                    return
                if event.get("stage") == "carrier_created":
                    try:
                        index = int(event.get("sourceIndex") or 0)
                        carrier = int(event.get("detailId") or 0)
                        item_id = chunk_ids[index] if 0 <= index < len(chunk_ids) else None
                        if item_id and carrier:
                            row = db.get(BatchItem, item_id)
                            if row is not None:
                                _mark_item_carrier(row, carrier)
                                db.flush()
                    except Exception:  # noqa: BLE001 - 记账失败不能拖垮主流程
                        logger.warning("记录载体 ID 失败 batch=%s event=%s",
                                       batch_id, event, exc_info=True)
                _progress.update({key: value for key, value in event.items()
                                  if key in {"stage", "processed", "verified", "saved", "failed",
                                             "warehouseId", "created", "detailId",
                                             "built", "need", "attempt", "rounds", "elapsed",
                                             "link", "error", "reason", "commonId",
                                             "copies", "sourceIndex", "deferred",
                                             "permanent", "needAuth", "action",
                                             "channel", "shopIndex", "shopTotal"}})
                progress_db = SessionLocal()
                try:
                    current = progress_db.get(Batch, batch_id)
                    if current is not None and current.status == "running":
                        current.settings = {**(current.settings or {}),
                                            "progress": dict(_progress)}
                        current.updated_at = now_ts()
                        progress_db.commit()
                except Exception:
                    progress_db.rollback()
                    logger.warning("Could not persist claim progress for %s", batch_id,
                                   exc_info=True)
                finally:
                    progress_db.close()
            stop_after_chunk = False
            paused_chunk = False
            unknown_outcome_stop = False
            permanent_error = False
            unknown_message = "处理失败或结果未知，请先在采集箱核对"
            try:
                owner = (operator_service.get(db, batch.operator_id)
                         if batch.operator_id is not None else None)
                if batch.operator_id is not None and owner is None:
                    raise errors.AppError(errors.FORBIDDEN,
                                          "任务所属账号已失效", status=403)
                if owner is not None:
                    operator_service.require_enabled(owner)
                _validate_member_items(
                    db,
                    [str(raw.get("warehouseId") or "").strip() for raw in chunk],
                    owner,
                    batch.account_id,
                )
                result = publish_service.publish(
                    db, body, _log_operator_id=batch.operator_id, _claim_progress=report,
                    _category_trees=category_trees,
                    _reuse_carriers=reuse_map,
                    _should_pause=pause_flag.is_set)
                paused_chunk = bool(isinstance(result, dict) and result.get("paused"))
                succeeded, failure_messages, known_outcome = _claim_chunk_outcome(
                    result, chunk)
                if paused_chunk:
                    known_outcome = True
                _mark_items_covered(db, item_ids[start:start + len(chunk)], succeeded, chunk)
                if not known_outcome:
                    stop_after_chunk = True
                    unknown_outcome_stop = True
                    logger.warning(
                        "Claim job %s batch at %s returned an unknown outcome",
                        batch_id, start)
                db.commit()
                upstream_retries = 0
            except Exception as exc:
                db.rollback()
                succeeded = set()
                failure_messages = {}
                paused_chunk = False
                if _is_busy_conflict(exc):
                    if busy_deadline is None:
                        busy_deadline = time.monotonic() + BUSY_WAIT_MAX_SECONDS
                    remaining = busy_deadline - time.monotonic()
                    if remaining > 0:
                        waited = BUSY_WAIT_MAX_SECONDS - int(remaining)
                        logger.info(
                            "Claim job %s 等待其他任务释放商品锁（已等 %d 秒）",
                            batch_id, waited)
                        db.expire_all()
                        batch = batch_service.get(db, batch_id)
                        batch.settings = {**(batch.settings or {}), "progress": {
                            **((batch.settings or {}).get("progress") or {}),
                            "stage": "waiting_lock",
                            "waitSeconds": waited}}
                        batch.updated_at = now_ts()
                        db.commit()
                        time.sleep(min(BUSY_WAIT_STEP_SECONDS, remaining))
                        continue
                if _is_upstream_transient(exc) and upstream_retries < len(UPSTREAM_RETRY_BACKOFF):
                    delay = UPSTREAM_RETRY_BACKOFF[upstream_retries]
                    upstream_retries += 1
                    logger.warning(
                        "Claim job %s 上游瞬时故障（第 %d/%d 次重试，%.0f 秒后）：%s",
                        batch_id, upstream_retries, len(UPSTREAM_RETRY_BACKOFF),
                        delay, exc)
                    db.expire_all()
                    batch = batch_service.get(db, batch_id)
                    batch.settings = {**(batch.settings or {}), "progress": {
                        **((batch.settings or {}).get("progress") or {}),
                        "stage": "retrying_upstream",
                        "retry": upstream_retries,
                        "retryDelay": delay,
                        "reason": str(getattr(exc, "message", "") or exc)[:160]}}
                    batch.updated_at = now_ts()
                    db.commit()
                    time.sleep(delay)
                    continue
                stop_after_chunk = True
                if _is_permanent_error(exc):
                    stop_after_chunk = True
                    unknown_outcome_stop = True
                    permanent_error = True
                    unknown_message = str(getattr(exc, "message", "") or exc)[:500]
                    permanent_detail = _permanent_error_record(exc)
                    batch = batch_service.get(db, batch_id)
                    errors_log = list(batch.errors or [])
                    if not any(isinstance(row, dict) and row.get("kind") == "permanent"
                               for row in errors_log):
                        errors_log.append(permanent_detail)
                    batch.errors = errors_log
                    batch.settings = {**(batch.settings or {}), "progress": {
                        **((batch.settings or {}).get("progress") or {}),
                        "stage": "blocked",
                        "permanent": True,
                        "needAuth": bool(permanent_detail.get("needAuth")),
                        "reason": permanent_detail["message"],
                        "action": permanent_detail.get("action", ""),
                        "fixedAt": ""}}
                    batch.updated_at = now_ts()
                    db.commit()
                    logger.warning("Claim job %s 命中永久错误，整批停止：%s",
                                   batch_id, unknown_message)
                else:
                    unknown_message = f"处理失败或结果未知，请先在采集箱核对：{exc}"[:500]
                logger.warning("Claim job %s batch at %s failed", batch_id, start, exc_info=True)
            db.expire_all()
            batch = batch_service.get(db, batch_id)
            rows = list(batch.results or [])
            settled = 0
            for item_id in chunk_ids:
                item = db.get(BatchItem, item_id)
                if paused_chunk and item.detail_id not in succeeded:
                    item.status = "pending"
                    item.message = "已暂停，尚未处理"
                    item.attempt = max(0, int(item.attempt or 0) - 1)
                    continue
                item.status = "ok" if item.detail_id in succeeded else "failed"
                if item.status == "ok":
                    item.message = "认领成功"
                else:
                    item.message = (failure_messages.get(item.detail_id)
                                    or (unknown_message if stop_after_chunk
                                        else "认领失败，旧版回执未提供单件原因"))
                rows.append({"detailId": item.detail_id, "status": item.status,
                             "message": item.message, "at": now_ts()})
                settled += 1
            batch.current_index = start + (settled if paused_chunk else len(chunk))
            batch.results = rows
            batch.updated_at = now_ts()
            db.commit()
            upstream_retries = 0
            if paused_chunk:
                paused_stop = True
                break
            if unknown_outcome_stop:
                break
            start += COPY_BATCH_SIZE
        if paused_stop:
            batch.status = "paused"
        else:
            batch.status = (
                "failed"
                if any(row.status == "failed" for row in batch_service.items_of(db, batch_id))
                else "done"
            )
        batch.finished_at = now_ts()
        batch.settings = {**(batch.settings or {}), "progress": {
            **(batch.settings or {}).get("progress", {}), "stage": batch.status}}
        if not paused_stop:
            _ensure_failure_reason(db, batch, batch_id)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Claim job %s stopped unexpectedly", batch_id)
        try:
            batch = batch_service.get(db, batch_id)
            if batch.status == "running":
                rows = list(batch.results or [])
                for item in batch_service.items_of(db, batch_id):
                    if item.status == "running":
                        item.status = "failed"
                        item.message = "任务中断，入箱结果未知，请先到采集箱核对"
                        rows.append({"detailId": item.detail_id, "status": "failed",
                                     "message": item.message, "at": now_ts()})
                batch.results = rows
                batch.current_index = len(rows)
                batch.status = "failed"
                batch.errors = [*(batch.errors or []), {
                    "kind": "interrupted", "code": "claim_interrupted",
                    "message": "任务中断，入箱结果未知，请先到采集箱核对",
                    "action": "到妙手采集箱核对已入箱的商品，再对没有入箱的重新认领。",
                    "needAuth": False, "at": now_ts()}]
                batch.finished_at = now_ts()
                batch.updated_at = now_ts()
                db.commit()
        except Exception:
            db.rollback()
            logger.exception("Could not finalize interrupted claim job %s", batch_id)
    finally:
        db.close()
        clear_pause(batch_id)
