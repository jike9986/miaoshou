from __future__ import annotations
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from sqlalchemy.orm import Session
from core.utils import now_ts
from models.audit_log import AuditLog
from models.operator import Operator
logger = logging.getLogger(__name__)
MESSAGE_MAX_LENGTH = 500
def record(
    db: Session,
    *,
    operator: Operator | None,
    action: str,
    target_kind: str = "",
    target_id: str = "",
    account_id: int | None = None,
    shop_id: str = "",
    result: str = "success",
    message: str = "",
    detail: dict[str, Any] | None = None,
) -> None:
    try:
        _write(db, operator=operator, action=action, target_kind=target_kind,
               target_id=target_id, account_id=account_id, shop_id=shop_id,
               result=result, message=message, detail=detail)
    except Exception:  # noqa: BLE001 - 见模块 docstring：审计失败不连累业务
        logger.exception("审计写入失败（已忽略，业务不受影响）action=%s target=%s/%s",
                         action, target_kind, target_id)
def _snapshot_operator(operator: Operator | None) -> Operator | None:
    if operator is None:
        return None
    try:
        ident = operator.id
        name = operator.name
    except Exception:  # noqa: BLE001 - 会话已废时读属性会抛，退化成「不知道是谁」
        logger.debug("审计：操作员信息读取失败（已忽略）", exc_info=True)
        return None
    if ident is None:
        return None
    return Operator(id=ident, name=name or "", token="", enabled=True,
                    is_admin=False)
def _reattach_operator(db: Session, who: Operator | None) -> Operator | None:
    if who is None:
        return None
    exists = (db.query(Operator.id).filter(Operator.id == who.id).one_or_none())
    if exists is not None:
        return who
    logger.info("审计：操作员 %s(id=%s) 已不在库中，本条只记名字不记 id",
                who.name, who.id)
    return Operator(id=None, name=who.name or "", token="", enabled=True,
                    is_admin=False)
def record_failure(
    *,
    operator: Operator | None,
    action: str,
    target_kind: str = "",
    target_id: str = "",
    account_id: int | None = None,
    shop_id: str = "",
    message: str = "",
    detail: dict[str, Any] | None = None,
    db: Session | None = None,
) -> None:
    who = _snapshot_operator(operator)
    if db is not None:
        try:
            db.rollback()
        except Exception:  # noqa: BLE001 - 会话可能已经废了，回滚失败不影响写审计
            logger.exception("审计（失败记录）前回滚调用方会话失败（已忽略）")
    try:
        from db.session import session_scope
        with session_scope() as own:
            _write(own, operator=_reattach_operator(own, who),
                   action=action, target_kind=target_kind,
                   target_id=target_id, account_id=account_id, shop_id=shop_id,
                   result="failed", message=message, detail=detail)
    except Exception:  # noqa: BLE001 - 同上：审计失败绝不连累业务
        logger.exception("审计（失败记录）写入失败（已忽略）action=%s target=%s/%s",
                         action, target_kind, target_id)
@contextmanager
def guard(
    db: Session,
    *,
    operator: Operator | None,
    action: str,
    target_kind: str = "",
    target_id: str = "",
    account_id: int | None = None,
    shop_id: str = "",
    detail: dict[str, Any] | None = None,
) -> Iterator[None]:
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - 原样抛出，只是顺手记一笔
        record_failure(
            db=db,
            operator=operator, action=action, target_kind=target_kind,
            target_id=target_id, account_id=account_id, shop_id=shop_id,
            message=_describe(exc), detail=detail)
        raise
def _describe(exc: BaseException) -> str:
    code = str(getattr(exc, "code", "") or type(exc).__name__)
    text = str(getattr(exc, "message", "") or str(exc) or "").strip()
    return f"{code}: {text}" if text else code
def _next_created_at(db: Session) -> float:
    from sqlalchemy import func
    latest = db.query(func.max(AuditLog.created_at)).scalar()
    stamp = now_ts()
    if latest is None:
        return stamp
    return max(stamp, round(float(latest) + 0.001, 3))
def _write(
    db: Session,
    *,
    operator: Operator | None,
    action: str,
    target_kind: str,
    target_id: str,
    account_id: int | None,
    shop_id: str,
    result: str,
    message: str,
    detail: dict[str, Any] | None,
) -> None:
    row = AuditLog(
        operator_id=getattr(operator, "id", None),
        operator_name=(getattr(operator, "name", "") or "")[:64],
        action=(action or "")[:32],
        target_kind=(target_kind or "")[:32],
        target_id=(target_id or "")[:64],
        account_id=_as_int(account_id),
        shop_id=(shop_id or "")[:32],
        result=(result or "success")[:16],
        message=(message or "")[:MESSAGE_MAX_LENGTH],
        detail=detail if isinstance(detail, dict) else {},
        created_at=_next_created_at(db),
    )
    with db.begin_nested():
        db.add(row)
        db.flush()
def _as_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
def query(
    db: Session,
    *,
    operator_id: Any = None,
    action: str | None = None,
    target_kind: str | None = None,
    target_id: str | None = None,
    result: str | None = None,
    limit: int = 50,
    before: float | None = None,
) -> dict[str, Any]:
    q = db.query(AuditLog)
    ident = _as_int(operator_id)
    if ident is not None:
        q = q.filter(AuditLog.operator_id == ident)
    if action:
        q = q.filter(AuditLog.action == action)
    if target_kind:
        q = q.filter(AuditLog.target_kind == target_kind)
    if target_id:
        q = q.filter(AuditLog.target_id == target_id)
    if result:
        q = q.filter(AuditLog.result == result)
    if before:
        q = q.filter(AuditLog.created_at < float(before))
    size = max(1, min(int(limit or 50), 200))
    rows = (q.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(size + 1).all())
    has_more = len(rows) > size
    rows = rows[:size]
    total = q.count()
    return {
        "items": [serialize(row) for row in rows],
        "total": total,
        "nextBefore": rows[-1].created_at if (rows and has_more) else None,
        "hasMore": has_more,
    }
def serialize(row: AuditLog) -> dict[str, Any]:
    detail = row.detail if isinstance(row.detail, dict) else {}
    return {
        "id": str(row.id),
        "operatorId": str(row.operator_id) if row.operator_id else None,
        "operatorName": row.operator_name or "",
        "action": row.action or "",
        "targetKind": row.target_kind or "",
        "targetId": row.target_id or "",
        "targetLabel": _target_label(row, detail),
        "accountId": str(row.account_id) if row.account_id else None,
        "shopId": row.shop_id or "",
        "result": row.result or "success",
        "message": row.message or "",
        "details": detail,
        "detail": detail,
        "createdAt": row.created_at,
    }
def _target_label(row: AuditLog, detail: dict[str, Any]) -> str:
    kind = (row.target_kind or "").strip()
    ident = (row.target_id or "").strip()
    name = str(detail.get("name") or detail.get("title") or "").strip()
    if kind == "product":
        return f"商品 {ident}" if ident else "商品"
    if kind == "batch":
        return f"批次 {ident}" if ident else "批次"
    if kind == "publish":
        return f"发布 {ident}" if ident else "发布"
    if kind == "operator":
        return f"操作员「{name}」" if name else (f"操作员 {ident}" if ident else "操作员")
    if kind == "schedule":
        return f"定时任务「{name}」" if name else (f"定时任务 {ident}" if ident else "定时任务")
    if kind == "setting":
        return f"共享设置「{name}」" if name else "共享设置"
    if kind == "template":
        return f"定价模板「{name}」" if name else "定价模板"
    if kind == "title":
        return f"标题 {ident}" if ident else "标题"
    if kind:
        return f"{kind} {ident}".strip()
    return ident
