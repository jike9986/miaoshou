from __future__ import annotations
import contextlib
import inspect
import json
import logging
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from typing import Any
from sqlalchemy.orm import Session
from core import errors
from core.locks import session_lock
from core.utils import new_batch_id, now_ts, sha256_hex
from models.account import Account
from models.batch import Batch, BatchItem
from models.operator import Operator
from services import account_service, operator_service
logger = logging.getLogger(__name__)
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_PAUSED = "paused"
STATUS_STOPPED = "stopped"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
BATCH_STATUSES = (STATUS_PENDING, STATUS_RUNNING, STATUS_PAUSED,
                  STATUS_STOPPED, STATUS_DONE, STATUS_FAILED)
ITEM_PENDING = "pending"
ITEM_RUNNING = "running"
ITEM_OK = "ok"
ITEM_FAILED = "failed"
ITEM_SKIPPED = "skipped"
_TERMINAL = (STATUS_DONE,)
_ACTIVE = (STATUS_PENDING, STATUS_RUNNING, STATUS_PAUSED)
_DELETABLE = (STATUS_DONE, STATUS_STOPPED, STATUS_FAILED)
UNKNOWN_MARK = "保存可能已提交"
MAX_ITEMS = 200
MAX_ATTEMPT = 5
def serialize(batch: Batch, *, operator_name: str = "") -> dict[str, Any]:
    items = batch.results if isinstance(batch.results, list) else []
    return {
        "id": batch.id,
        "status": batch.status or STATUS_PENDING,
        "accountId": str(batch.account_id) if batch.account_id else None,
        "shopId": batch.shop_id or "",
        "detailIds": [str(value) for value in (batch.detail_ids or [])],
        "currentIndex": int(batch.current_index or 0),
        "settings": batch.settings if isinstance(batch.settings, dict) else {},
        "results": items,
        "errors": batch.errors if isinstance(batch.errors, list) else [],
        "createdAt": batch.created_at,
        "updatedAt": batch.updated_at,
        "finishedAt": batch.finished_at,
        "operatorName": operator_name or "",
        "remaining": _remaining(batch),
    }
def operator_names(db: Session) -> dict[int, str]:
    from models.operator import Operator
    return {row.id: (row.name or "") for row in db.query(Operator).all()}
def serialize_item(item: BatchItem) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "batchId": item.batch_id,
        "detailId": item.detail_id,
        "status": item.status or ITEM_PENDING,
        "message": item.message or "",
        "payloadHash": item.payload_hash or "",
        "attempt": int(item.attempt or 0),
        "createdAt": item.created_at,
        "updatedAt": item.updated_at,
    }
def _remaining(batch: Batch) -> int:
    total = len(batch.detail_ids or [])
    rows = batch.results if isinstance(batch.results, list) else []
    done = sum(1 for row in rows
               if isinstance(row, Mapping) and row.get("status") in (ITEM_OK, ITEM_SKIPPED))
    return max(0, total - done)
def _is_global_operator(operator: Operator | None) -> bool:
    return operator is None or operator_service.role_of(operator) in {
        operator_service.ROLE_ADMIN, operator_service.ROLE_TEACHER,
    }
def _assert_access(db: Session, batch: Batch,
                   operator: Operator | None) -> None:
    if _is_global_operator(operator):
        return
    if operator is None or batch.operator_id != operator.id:
        raise errors.not_found(f"批次 {batch.id} 不存在", batchId=batch.id)
    if batch.account_id is None or not account_service.has_account_access(
            db, batch.account_id, operator.id):
        raise errors.not_found(f"批次 {batch.id} 不存在", batchId=batch.id)
def get(db: Session, batch_id: str,
        operator: Operator | None = None) -> Batch:
    text = str(batch_id or "").strip()
    if not text:
        raise errors.validation("批次 id 不能为空", field="batchId")
    batch = db.query(Batch).filter(Batch.id == text).one_or_none()
    if batch is None:
        raise errors.not_found(f"批次 {text} 不存在", batchId=text)
    _assert_access(db, batch, operator)
    return batch
def items_of(db: Session, batch_id: str) -> list[BatchItem]:
    return (db.query(BatchItem)
            .filter(BatchItem.batch_id == batch_id)
            .order_by(BatchItem.id.asc())
            .all())
def list_batches(db: Session, account_id: Any = None, limit: int = 50,
                 operator_id: int | None = None,
                 operator: Operator | None = None) -> dict[str, Any]:
    query = db.query(Batch)
    if account_id not in (None, ""):
        text = str(account_id)
        if not text.isdigit():
            raise errors.validation("accountId 必须是数字", field="accountId", value=account_id)
        if (operator is not None and not _is_global_operator(operator)
                and not account_service.has_account_access(
                    db, int(text), operator.id)):
            raise errors.AppError(errors.FORBIDDEN, "无权访问其他学员的妙手账号", status=403)
        query = query.filter(Batch.account_id == int(text))
    if operator_id is not None:
        query = query.filter(Batch.operator_id == operator_id)
    if operator is not None and not _is_global_operator(operator):
        query = query.filter(Batch.operator_id == operator.id)
    count = max(1, min(int(limit or 50), 200))
    all_rows = query.order_by(Batch.created_at.desc(), Batch.id.desc()).all()
    visible = [row for row in all_rows
               if (row.settings or {}).get("kind") != "warehouse_claim"
               and (operator is None or _is_global_operator(operator)
                    or (row.account_id is not None
                        and account_service.has_account_access(
                            db, row.account_id, operator.id)))]
    total = len(visible)
    rows = visible[:count]
    operators = operator_names(db)
    return {"items": [serialize(row, operator_name=operators.get(row.operator_id or 0, ""))
                      for row in rows],
            "total": total}
def _clean_detail_ids(values: Iterable[Any]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        text = str(value).strip()
        if not text:
            continue
        if not text.isdigit():
            raise errors.validation(f"detailId 必须是数字：{text}", field="detailIds",
                                    value=text)
        if text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
    return cleaned
def active_batch(db: Session, *, account_id: Any, shop_id: Any) -> Batch | None:
    query = (db.query(Batch)
             .filter(Batch.status.in_(_ACTIVE), Batch.shop_id == str(shop_id or "")))
    if account_id in (None, ""):
        query = query.filter(Batch.account_id.is_(None))
    else:
        query = query.filter(Batch.account_id == int(account_id))
    return query.order_by(Batch.created_at.desc()).first()
def create(db: Session, *, account_id: Any, shop_id: Any,
           detail_ids: Iterable[Any], settings: Mapping[str, Any] | None = None,
           operator_id: int | None = None,
           operator: Operator | None = None) -> Batch:
    ids = _clean_detail_ids(detail_ids)
    if not ids:
        raise errors.validation("请至少选择一件商品", field="detailIds")
    if len(ids) > MAX_ITEMS:
        raise errors.validation(f"一个批次最多 {MAX_ITEMS} 件", field="detailIds",
                                value=len(ids))
    shop_text = str(shop_id or "").strip()
    if not shop_text:
        raise errors.validation("缺少 shopId", field="shopId")
    if not shop_text.isdigit():
        raise errors.validation("shopId 必须是数字", field="shopId", value=shop_id)
    account_pk: int | None = None
    if account_id not in (None, ""):
        text = str(account_id)
        if not text.isdigit():
            raise errors.validation("accountId 必须是数字", field="accountId",
                                    value=account_id)
        account_pk = int(text)
        if db.query(Account).filter(Account.id == account_pk).one_or_none() is None:
            raise errors.not_found(f"账号 {account_pk} 不存在", accountId=account_pk)
        if (operator is not None and not _is_global_operator(operator)
                and not account_service.has_account_access(
                    db, account_pk, operator.id)):
            raise errors.AppError(errors.FORBIDDEN, "无权访问其他学员的妙手账号", status=403)
    if operator is not None:
        if operator_id is not None and int(operator_id) != int(operator.id):
            raise errors.AppError(errors.FORBIDDEN, "批次创建人身份不匹配", status=403)
        operator_id = operator.id
    lock_key = f"batch:create:{account_pk if account_pk is not None else '-'}:{shop_text}"
    with session_lock(db, [lock_key],
                      busy_message="正在为这个店铺建批次，请稍后重试"):
        existing = active_batch(db, account_id=account_pk, shop_id=shop_text)
        if existing is not None:
            raise errors.busy(
                "已有未完成的批次，请先停止或等待完成",
                batchId=existing.id, status=existing.status,
                remaining=_remaining(existing))
        batch = Batch(
            id=new_batch_id("bat"),
            status=STATUS_PENDING,
            account_id=account_pk,
            shop_id=shop_text,
            detail_ids=ids,
            current_index=0,
            settings=dict(settings or {}),
            results=[],
            errors=[],
            operator_id=operator_id,
        )
        db.add(batch)
        db.flush()
        for detail_id in ids:
            db.add(BatchItem(batch_id=batch.id, detail_id=detail_id, status=ITEM_PENDING))
        db.flush()
    return batch
def snapshot_hash(response: Mapping[str, Any] | None) -> str:
    block = (response or {}).get("data")
    if block is None:
        block = response or {}
    try:
        canonical = json.dumps(block, sort_keys=True, ensure_ascii=False,
                               separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        canonical = repr(block)
    return sha256_hex(canonical.encode("utf-8"))
def _default_loader(client: Any, detail_id: str, shop_id: str) -> dict[str, Any]:
    return client.shop_detail(detail_id, shop_id)
def _default_processor(db: Session, account: Account, client: Any, detail_id: str,
                       shop_id: str, settings: Mapping[str, Any],
                       operator_id: int | None = None) -> dict[str, Any]:
    from services import warehouse_service
    product = warehouse_service.save_from_collect_box(
        db, account, client,
        detail_id=detail_id, shop_id=shop_id,
        language=str(settings.get("language") or ""),
        group_id=settings.get("groupId"),
        price_template=settings.get("template"),
        exchange_rate=settings.get("exchangeRate"),
        enforce_pre_save=bool(settings.get("save", True)),
        operator_id=operator_id,
        automation_result=bool(settings.get("save", True)),
    )
    images: dict[str, Any] | None = None
    if settings.get("processImages") and settings.get("save", True):
        try:
            images = warehouse_service.attach_image_translation(
                db, product,
                limit=int(settings.get("mainImageCount") or 0),
                source_images=[str(url) for url in (product.get("images") or [])],
            )
        except errors.AppError as exc:
            images = {"submitted": 0, "failed": 0, "reason": exc.message}
    return {"product": product, "images": images}
def _advance(batch: Batch, rows: list[BatchItem]) -> None:
    index = max(0, min(int(batch.current_index or 0), len(rows)))
    while index < len(rows) and rows[index].status in (ITEM_OK, ITEM_SKIPPED):
        index += 1
    batch.current_index = index
    if index >= len(rows) and rows and batch.status != STATUS_STOPPED:
        batch.status = STATUS_DONE
        batch.finished_at = now_ts()
def _record(batch: Batch, item: BatchItem) -> None:
    rows = batch.results if isinstance(batch.results, list) else []
    entry = {"detailId": item.detail_id, "status": item.status,
             "message": item.message or "", "attempt": int(item.attempt or 0),
             "at": now_ts()}
    updated: list[Any] = []
    replaced = False
    for row in rows:
        if isinstance(row, Mapping) and str(row.get("detailId")) == item.detail_id:
            updated.append(entry)
            replaced = True
        else:
            updated.append(row)
    if not replaced:
        updated.append(entry)
    batch.results = updated
def _fail(db: Session, batch: Batch, item: BatchItem, message: str, *,
          unknown: bool = False) -> None:
    item.status = ITEM_FAILED
    item.message = f"{UNKNOWN_MARK}：{message}" if unknown else message
    item.attempt = int(item.attempt or 0) + 1
    item.updated_at = now_ts()
    batch.updated_at = now_ts()
    batch.status = STATUS_FAILED
    _record(batch, item)
    errors_log = batch.errors if isinstance(batch.errors, list) else []
    batch.errors = (list(errors_log) + [{"detailId": item.detail_id,
                                         "message": message,
                                         "attempt": item.attempt, "at": now_ts(),
                                         "unknownResult": bool(unknown)}])[-50:]
    _seal_if_exhausted(batch, rows_of(db, batch))
def rows_of(db: Session, batch: Batch) -> list[BatchItem]:
    db.flush()
    return (db.query(BatchItem)
            .filter(BatchItem.batch_id == batch.id)
            .order_by(BatchItem.id.asc())
            .all())
def _seal_if_exhausted(batch: Batch, rows: list[BatchItem]) -> None:
    if not any(row.status in (ITEM_PENDING, ITEM_RUNNING) for row in rows):
        batch.finished_at = batch.finished_at or now_ts()
def _bind_operator_id(processor: Callable[..., dict[str, Any]],
                      operator_id: int | None) -> Callable[..., dict[str, Any]]:
    try:
        params = inspect.signature(processor).parameters
    except (TypeError, ValueError):
        return processor
    accepts = ("operator_id" in params
               or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()))
    return partial(processor, operator_id=operator_id) if accepts else processor
def run_once(db: Session, batch_id: str, *,
             loader: Callable[..., dict[str, Any]] | None = None,
             processor: Callable[..., dict[str, Any]] | None = None,
             account: Account | None = None,
             client: Any = None,
             operator: Operator | None = None) -> dict[str, Any]:
    batch = get(db, batch_id, operator=operator)
    rows = items_of(db, batch.id)
    if not rows:
        raise errors.not_found(f"批次 {batch.id} 没有子项", batchId=batch.id)
    if batch.status == STATUS_PAUSED:
        return _outcome(db, batch, None, message="批次已暂停，resume 后才能继续推进")
    if batch.status == STATUS_STOPPED:
        return _outcome(db, batch, None, message="批次已停止，请 retry-failed 或新建批次")
    if batch.status == STATUS_FAILED:
        return _outcome(db, batch, None,
                        message="批次已失败，请先调用 retry-failed 重试失败商品")
    if batch.status in _TERMINAL:
        return _outcome(db, batch, None, message="批次已完成，没有可推进的条目")
    _advance(batch, rows)
    if batch.current_index >= len(rows):
        batch.status = STATUS_DONE
        batch.finished_at = batch.finished_at or now_ts()
        db.flush()
        return _outcome(db, batch, None, message="批次已完成，没有可推进的条目")
    item = rows[batch.current_index]
    detail_id = item.detail_id
    shop_id = batch.shop_id or ""
    settings = batch.settings if isinstance(batch.settings, dict) else {}
    load = loader or _default_loader
    owned_client = False
    target = account
    if client is None:
        from services import account_service
        target = target or account_service.require_account(db, batch.account_id)
        client = account_service.account_client(target)
        owned_client = True
    elif target is None:
        from services import account_service
        target = account_service.require_account(db, batch.account_id)
    try:
        try:
            snapshot = load(client, detail_id, shop_id)
        except errors.AppError:
            raise
        except Exception as exc:  # noqa: BLE001 - 上游异常统一算这件失败
            _fail(db, batch, item, _message_of(exc), unknown=True)
            db.flush()
            return _outcome(db, batch, item, advanced=False, message=item.message)
        digest = snapshot_hash(snapshot)
        previous = _submitted_before(db, batch, detail_id, digest)
        if previous is not None:
            item.status = ITEM_OK
            item.payload_hash = digest
            item.message = f"同店铺已有同快照的成功记录（批次 {previous.batch_id}），跳过重复提交"
            item.updated_at = now_ts()
            _record(batch, item)
            batch.current_index = min(int(batch.current_index or 0) + 1, len(rows))
            batch.updated_at = now_ts()
            _advance(batch, rows_of(db, batch))
            db.flush()
            return _outcome(db, batch, item, advanced=True, message=item.message)
        if item.status == ITEM_RUNNING and item.payload_hash == digest:
            raise errors.AppError(
                errors.RETRY_UNSAFE,
                f"商品 {detail_id} 上一次保存可能已提交，请先在妙手核对，"
                "确认未保存后再调用 retry-failed（带 allowUnknown=true）",
                status=409,
                details={"detailId": detail_id, "batchId": batch.id,
                         "payloadHash": digest})
        if int(item.attempt or 0) >= MAX_ATTEMPT:
            raise errors.AppError(
                errors.RETRY_UNSAFE,
                f"商品 {detail_id} 已失败 {item.attempt} 次，请人工核对该商品后再重试",
                status=409,
                details={"detailId": detail_id, "attempt": int(item.attempt or 0)})
        item.status = ITEM_RUNNING
        item.payload_hash = digest
        item.message = ""
        item.updated_at = now_ts()
        batch.status = STATUS_RUNNING
        batch.updated_at = now_ts()
        db.commit()
        run = processor
        if run is None:
            run = _bind_operator_id(_default_processor, batch.operator_id)
        try:
            result = run(db, target, client, detail_id, shop_id, settings)
        except errors.AppError as exc:
            _fail(db, batch, item, _message_of(exc),
                  unknown=exc.code in (errors.UPSTREAM_UNKNOWN_RESULT,
                                       errors.UPSTREAM_TIMEOUT))
            db.flush()
            return _outcome(db, batch, item, advanced=False, message=item.message)
        except Exception as exc:  # noqa: BLE001 - 任何异常都只影响这一件
            logger.exception("批次 %s 处理商品 %s 失败", batch.id, detail_id)
            _fail(db, batch, item, _message_of(exc), unknown=True)
            db.flush()
            return _outcome(db, batch, item, advanced=False, message=item.message)
    finally:
        if owned_client and client is not None:
            with contextlib.suppress(Exception):  # noqa: BLE001
                client.close()
    item.status = ITEM_OK
    item.message = ""
    item.updated_at = now_ts()
    batch.current_index = min(int(batch.current_index or 0) + 1, len(rows))
    batch.updated_at = now_ts()
    _record(batch, item)
    _advance(batch, rows_of(db, batch))
    db.flush()
    body = result if isinstance(result, Mapping) else {}
    product = body.get("product") if isinstance(body.get("product"), Mapping) else None
    outcome = _outcome(db, batch, item, advanced=True,
                       message=f"商品 {detail_id} 处理完成", product=product)
    if body.get("images") is not None:
        outcome["images"] = body["images"]
    return outcome
def _submitted_before(db: Session, batch: Batch, detail_id: str,
                      digest: str) -> BatchItem | None:
    return (db.query(BatchItem)
            .join(Batch, Batch.id == BatchItem.batch_id)
            .filter(Batch.shop_id == (batch.shop_id or ""),
                    BatchItem.detail_id == detail_id,
                    BatchItem.payload_hash == digest,
                    BatchItem.status == ITEM_OK,
                    BatchItem.batch_id != batch.id)
            .order_by(BatchItem.id.desc())
            .first())
def _outcome(db: Session, batch: Batch, item: BatchItem | None, *,
             advanced: bool = False,
             message: str = "", product: Mapping[str, Any] | None = None,
             operator_name: str = "") -> dict[str, Any]:
    if not operator_name:
        operator_name = operator_names(db).get(batch.operator_id or 0, "")
    body: dict[str, Any] = {
        "batch": serialize(batch, operator_name=operator_name),
        "item": serialize_item(item) if item is not None else None,
        "advanced": bool(advanced),
        "message": message,
    }
    if product is not None:
        body["product"] = dict(product)
    return body
def _message_of(exc: BaseException) -> str:
    text = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    return text[:500]
def control(db: Session, batch_id: str, action: Any,
            operator: Operator | None = None) -> dict[str, Any]:
    command = str(action or "").strip().lower()
    if command not in ("pause", "resume", "stop"):
        raise errors.validation("action 只能是 pause / resume / stop", field="action",
                                value=action)
    batch = get(db, batch_id, operator=operator)
    rows = items_of(db, batch.id)
    if command == "pause":
        if batch.status not in (STATUS_RUNNING, STATUS_PENDING):
            raise errors.validation(f"批次当前状态是 {batch.status}，不能暂停",
                                    field="action", value=command)
        batch.status = STATUS_PAUSED
        message = "批次已暂停"
    elif command == "resume":
        if batch.status != STATUS_PAUSED:
            raise errors.validation(f"批次当前状态是 {batch.status}，不在暂停状态",
                                    field="action", value=command)
        batch.status = STATUS_RUNNING
        message = "批次已继续"
    else:
        if batch.status in _TERMINAL:
            raise errors.validation("批次已完成，不能停止", field="action", value=command)
        skipped = 0
        for row in rows:
            if row.status in (ITEM_PENDING, ITEM_RUNNING):
                row.status = ITEM_SKIPPED
                row.message = "批次已停止，未处理"
                row.updated_at = now_ts()
                _record(batch, row)
                skipped += 1
        batch.status = STATUS_STOPPED
        batch.finished_at = now_ts()
        message = f"批次已停止，{skipped} 件标为跳过"
    batch.updated_at = now_ts()
    db.flush()
    return {"batch": serialize(batch, operator_name=operator_names(db).get(
                batch.operator_id or 0, "")), "message": message}
def retry_failed(db: Session, batch_id: str, *, allow_unknown: bool = False,
                 operator: Operator | None = None) -> dict[str, Any]:
    batch = get(db, batch_id, operator=operator)
    if batch.status in _TERMINAL:
        raise errors.validation("批次已完成，没有可重试的商品", field="batchId",
                                value=batch.id)
    rows = items_of(db, batch.id)
    targets = [row for row in rows if row.status == ITEM_FAILED]
    if not targets:
        raise errors.validation("当前批次没有失败的商品", field="batchId", value=batch.id)
    if not allow_unknown:
        unknown = [row.detail_id for row in targets
                   if UNKNOWN_MARK in (row.message or "")]
        if unknown:
            raise errors.AppError(
                errors.RETRY_UNSAFE,
                f"有 {len(unknown)} 件保存结果未知，请先在妙手核对："
                + "、".join(unknown[:5]),
                status=409,
                details={"detailIds": unknown[:20], "batchId": batch.id})
    for row in targets:
        row.status = ITEM_PENDING
        if allow_unknown and UNKNOWN_MARK in (row.message or ""):
            row.attempt = 0
        row.message = ""
        row.updated_at = now_ts()
    pending_indexes = [index for index, row in enumerate(rows)
                       if row.status in (ITEM_PENDING, ITEM_RUNNING)]
    batch.current_index = pending_indexes[0] if pending_indexes else 0
    batch.status = STATUS_RUNNING
    batch.finished_at = None
    batch.updated_at = now_ts()
    db.flush()
    return {"batch": serialize(batch, operator_name=operator_names(db).get(
                batch.operator_id or 0, "")), "retried": len(targets),
            "message": f"{len(targets)} 件已改回待处理"}
def delete(db: Session, batch_id: str,
           operator: Operator | None = None) -> dict[str, Any]:
    batch = get(db, batch_id, operator=operator)
    if batch.status not in _DELETABLE:
        raise errors.validation(
            f"批次状态是 {batch.status}，只有 done / stopped / failed 可以删除",
            field="batchId", value=batch.id)
    count = (db.query(BatchItem).filter(BatchItem.batch_id == batch.id).count())
    db.query(BatchItem).filter(BatchItem.batch_id == batch.id).delete(synchronize_session=False)
    db.delete(batch)
    db.flush()
    return {"deleted": True, "id": batch_id, "items": count}
