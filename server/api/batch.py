from __future__ import annotations
from typing import Any
from fastapi import APIRouter, Query
from api.deps import DbSession, OperatorDep, require_permission, require_writable
from schemas.requests import (
    BatchControlRequest,
    BatchCreateRequest,
    BatchRetryRequest,
)
from services import audit_service, batch_service
router = APIRouter(prefix="/batch", tags=["批次编排"],
                   dependencies=[require_permission("batch")])
def _automation_batch(db, batch_id, operator=None):
    batch = batch_service.get(db, batch_id, operator=operator)
    if (batch.settings or {}).get("kind") == "warehouse_claim":
        from core import errors
        raise errors.not_found("批次不存在", batchId=batch_id)
    return batch
@router.post("", status_code=201, summary="建批次（同账号同店铺只允许一条未完成的）")
def create_batch(payload: BatchCreateRequest, db: DbSession,
                 operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    with audit_service.guard(db, operator=operator, action="batch.create",
                             target_kind="batch", target_id="",
                             account_id=payload.accountId,
                             shop_id=str(payload.shopId or "")):
        batch = batch_service.create(
            db,
            account_id=payload.accountId,
            shop_id=payload.shopId,
            detail_ids=payload.detailIds,
            settings=payload.settings,
            operator=operator,
        )
        db.commit()
        batch = batch_service.get(db, batch.id, operator=operator)
    audit_service.record(db, operator=operator, action="batch.create",
                         target_kind="batch", target_id=batch.id,
                         account_id=batch.account_id, shop_id=batch.shop_id or "",
                         detail={"items": len(batch.detail_ids or [])})
    db.commit()
    return {"batch": batch_service.serialize(
                batch, operator_name=getattr(operator, "name", "")),
            "items": [batch_service.serialize_item(item)
                      for item in batch_service.items_of(db, batch.id)]}
@router.get("", summary="批次列表")
def list_batches(
    db: DbSession,
    operator: OperatorDep,
    accountId: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    return batch_service.list_batches(db, account_id=accountId, limit=limit,
                                       operator=operator)
@router.get("/{batch_id}", summary="批次详情（含逐件状态）")
def batch_detail(batch_id: str, db: DbSession,
                 operator: OperatorDep) -> dict[str, Any]:
    batch = _automation_batch(db, batch_id, operator=operator)
    return {"batch": batch_service.serialize(
                batch, operator_name=batch_service.operator_names(db).get(
                    batch.operator_id or 0, "")),
            "items": [batch_service.serialize_item(item)
                      for item in batch_service.items_of(db, batch.id)]}
@router.post("/{batch_id}/step", summary="推进一件（反复调用可跑完整批）")
def step_batch(batch_id: str, db: DbSession,
               operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    batch = _automation_batch(db, batch_id, operator=operator)
    with audit_service.guard(db, operator=operator, action="batch.step",
                             target_kind="batch", target_id=batch_id,
                             account_id=batch.account_id,
                             shop_id=batch.shop_id or ""):
        result = batch_service.run_once(db, batch_id, operator=operator)
        db.commit()
    item = result.get("item") if isinstance(result, dict) else None
    audit_service.record(
        db, operator=operator, action="batch.step", target_kind="batch",
        target_id=batch_id, account_id=batch.account_id,
        shop_id=batch.shop_id or "",
        result="success" if (result.get("advanced") or not item) else "blocked",
        message=str((item or {}).get("message") or "")[:500],
        detail={"advanced": bool(result.get("advanced")),
                "detailId": str((item or {}).get("detailId") or ""),
                "itemStatus": str((item or {}).get("status") or "")})
    db.commit()
    return result
@router.post("/{batch_id}/control", summary="暂停 / 继续 / 停止")
def control_batch(batch_id: str, payload: BatchControlRequest,
                  db: DbSession, operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    batch = _automation_batch(db, batch_id, operator=operator)
    with audit_service.guard(db, operator=operator, action="batch.control",
                             target_kind="batch", target_id=batch_id,
                             account_id=batch.account_id,
                             shop_id=batch.shop_id or "",
                             detail={"action": payload.action}):
        result = batch_service.control(db, batch_id, payload.action,
                                       operator=operator)
        db.commit()
    audit_service.record(db, operator=operator, action="batch.control",
                         target_kind="batch", target_id=batch_id,
                         account_id=batch.account_id, shop_id=batch.shop_id or "",
                         detail={"action": payload.action,
                                 "status": str((result.get("batch") or {}).get("status")
                                               or "")})
    db.commit()
    return result
@router.post("/{batch_id}/retry-failed", summary="把失败件改回待处理并重跑")
def retry_failed(batch_id: str, db: DbSession, operator: OperatorDep,
                 payload: BatchRetryRequest | None = None) -> dict[str, Any]:
    require_writable(db)
    batch = _automation_batch(db, batch_id, operator=operator)
    allow = bool(payload.allowUnknown) if payload is not None else False
    with audit_service.guard(db, operator=operator, action="batch.retry",
                             target_kind="batch", target_id=batch_id,
                             account_id=batch.account_id,
                             shop_id=batch.shop_id or "",
                             detail={"allowUnknown": allow}):
        result = batch_service.retry_failed(db, batch_id, allow_unknown=allow,
                                            operator=operator)
        db.commit()
    audit_service.record(db, operator=operator, action="batch.retry",
                         target_kind="batch", target_id=batch_id,
                         account_id=batch.account_id, shop_id=batch.shop_id or "",
                         detail={"allowUnknown": allow,
                                 "retried": int(result.get("retried") or 0)})
    db.commit()
    return result
@router.delete("/{batch_id}", summary="删除批次（只有 done / stopped / failed 可删）")
def delete_batch(batch_id: str, db: DbSession,
                 operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    batch = _automation_batch(db, batch_id, operator=operator)
    with audit_service.guard(db, operator=operator, action="batch.delete",
                             target_kind="batch", target_id=batch_id,
                             account_id=batch.account_id,
                             shop_id=batch.shop_id or ""):
        result = batch_service.delete(db, batch_id, operator=operator)
        db.commit()
    audit_service.record(db, operator=operator, action="batch.delete",
                         target_kind="batch", target_id=batch_id,
                         account_id=batch.account_id, shop_id=batch.shop_id or "")
    db.commit()
    return result
