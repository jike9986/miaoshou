"""Persistent warehouse-to-collection-box tasks."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Query

from api.deps import DbSession, OperatorDep, require_permission, require_writable
from core import errors
from schemas.requests import PublishRequest
from services import account_service, batch_service, claim_job_service

router = APIRouter(prefix="/claim-jobs", tags=["认领任务"],
                   dependencies=[require_permission("publish_claimed")])


@router.post("", status_code=201)
def create_job(payload: PublishRequest, background: BackgroundTasks, db: DbSession,
               operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    if not payload.accountId:
        raise errors.validation("请选择妙手账号", field="accountId")
    account = account_service.require_account(db, payload.accountId)
    account_service.require_shop(db, account, payload.shopId)
    body = payload.model_dump(by_alias=False, exclude_none=True)
    body["confirm"] = payload.confirm is True
    body["claimOnly"] = True
    batch = claim_job_service.create(db, body, account.id, getattr(operator, "id", None))
    db.commit()
    background.add_task(claim_job_service.run, batch.id)
    return {"batch": batch_service.serialize(batch),
            "items": [batch_service.serialize_item(row)
                      for row in batch_service.items_of(db, batch.id)]}


@router.get("")
def list_jobs(db: DbSession, operator: OperatorDep, accountId: str | None = None,
              limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    """任务台账。不传 accountId 就是「该操作者的全部任务」。

    `accountId` 从必填改成可选（2026-12-04）：一个发布动作会按商品所属
    账号拆成多个任务，只查当前选中账号会让刚建的任务全都不显示
    （负责人：「为什么创建了批次里面不显示」）。
    权限边界仍然由 `list_jobs` 里的 operator_id 过滤保证。
    """
    account = account_service.require_account(db, accountId) if accountId else None
    return claim_job_service.list_jobs(
        db, account.id if account else None, limit, operator=operator)


@router.get("/{batch_id}")
def job_detail(batch_id: str, db: DbSession, operator: OperatorDep,
               accountId: str) -> dict[str, Any]:
    account = account_service.require_account(db, accountId)
    batch = claim_job_service.get(db, batch_id, account.id, operator=operator)
    payload = batch_service.serialize(batch)
    # 明细页也要能看出是哪个账号、哪个店铺（只有数字对不上号）
    claim_job_service._decorate_names(db, [payload])
    return {"batch": payload,
            "items": [batch_service.serialize_item(row)
                      for row in batch_service.items_of(db, batch.id)]}


@router.post("/{batch_id}/continue", status_code=201)
def continue_job(batch_id: str, background: BackgroundTasks, db: DbSession,
                 operator: OperatorDep, accountId: str) -> dict[str, Any]:
    """继续一个中断的认领任务：只把**还没处理过**的商品重新排队。

    结果未知的那部分不会被带上（上游可能已经建出草稿，重认领会重复），
    必须由人先去采集箱核对。返回里的 `skipped` 就是这个数量。
    """
    require_writable(db)
    account = account_service.require_account(db, accountId)
    source = claim_job_service.get(db, batch_id, account.id, operator=operator)
    items = batch_service.items_of(db, source.id)
    skipped = sum(1 for item in items if item.status == "failed")
    batch = claim_job_service.continue_job(db, batch_id, account.id, operator=operator)
    db.commit()
    background.add_task(claim_job_service.run, batch.id)
    return {"batch": batch_service.serialize(batch), "skipped": skipped}


@router.post("/{batch_id}/pause")
def pause_job(batch_id: str, db: DbSession, operator: OperatorDep,
              accountId: str) -> dict[str, Any]:
    """暂停一个正在跑的认领任务（2026-12-15 负责人：认领到采集箱加暂停功能）。

    写完当前这件就收手：已写完的照常记成功，没动过的留在「待处理」，
    批次状态变成「已暂停」。之后用「继续未完成（N 件）」接着跑 ——
    上一轮建出的空壳载体按 carrier_id 复用，不会多建草稿。
    """
    require_writable(db)
    account = account_service.require_account(db, accountId)
    batch = claim_job_service.pause_job(db, batch_id, account.id, operator=operator)
    db.commit()
    return {"batch": batch_service.serialize(batch), "message": "已请求暂停，当前这件写完就停"}


@router.delete("/{batch_id}")
def delete_job(batch_id: str, db: DbSession, operator: OperatorDep,
               accountId: str) -> dict[str, Any]:
    """删除任务记录。发布任务与认领任务按 kind 分发到各自的 service。

    只删本地的批次台账，妙手侧已发出的商品不受影响（那是不可撤销动作）。
    """
    require_writable(db)
    account = account_service.require_account(db, accountId)
    batch = claim_job_service.get(db, batch_id, account.id, operator=operator)
    kind = str((batch.settings or {}).get("kind") or "")
    if kind == "publish_job":
        from services import publish_job_service

        result = publish_job_service.delete(db, batch_id, account.id, operator=operator)
    else:
        result = claim_job_service.delete(db, batch_id, account.id, operator=operator)
    db.commit()
    return result
