from __future__ import annotations
from typing import Any
from fastapi import APIRouter
from api.deps import CredentialsHeader, DbSession, OperatorDep, require_permission, require_writable
from api.helpers import parse_bool
from core import errors
from schemas.requests import ScheduleCreate, SchedulePatch
from services import account_service, audit_service, schedule_service
router = APIRouter(prefix="/schedules", tags=["定时发布"],
                   dependencies=[require_permission("schedule")])
def _task_of(result: Any) -> dict[str, Any]:
    if isinstance(result, dict) and isinstance(result.get("task"), dict):
        return result["task"]
    return result if isinstance(result, dict) else {}
@router.get("", summary="定时任务列表")
def list_schedules(db: DbSession,
    operator: OperatorDep, credentials: CredentialsHeader = None,
                   accountId: str | None = None,
                   enabled: str | None = None) -> dict[str, Any]:
    flag = None if enabled in (None, "") else parse_bool(enabled, "enabled")
    return schedule_service.list_schedules(db, account_id=accountId, enabled=flag,
                                           operator=operator)
@router.post("", status_code=201, summary="新建定时任务")
def create_schedule(payload: ScheduleCreate, db: DbSession,
                    operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    body = payload.model_dump(by_alias=False, exclude_none=True)
    result = schedule_service.create(db, body, operator=operator)
    db.commit()
    task = _task_of(result)
    audit_service.record(db, operator=operator, action="schedule.create",
                         target_kind="schedule",
                         target_id=str(task.get("id") or ""),
                         shop_id=str(task.get("shopId") or ""),
                         detail={"name": task.get("name") or "",
                                 "frequency": task.get("frequency") or "",
                                 "time": task.get("time") or "",
                                 "perRun": task.get("perRun") or 0})
    db.commit()
    return result
@router.patch("/{task_id}", summary="局部更新定时任务")
def patch_schedule(task_id: str, payload: SchedulePatch, db: DbSession,
                   operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    body = payload.model_dump(by_alias=False, exclude_unset=True)
    result = schedule_service.update(db, task_id, body, operator=operator)
    db.commit()
    task = _task_of(result)
    audit_service.record(db, operator=operator, action="schedule.patch",
                         target_kind="schedule", target_id=str(task_id),
                         shop_id=str(task.get("shopId") or ""),
                         detail={"name": task.get("name") or "",
                                 "fields": sorted(body)})
    db.commit()
    return result
@router.delete("/{task_id}", summary="删除定时任务（保留历史记录）")
def delete_schedule(task_id: str, db: DbSession,
                    operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    name = ""
    shop_id = ""
    try:
        row = schedule_service.get_schedule(db, task_id, operator=operator)
        name = str(row.name or "")
        shop_id = str(row.shop_id or "")
    except Exception:  # noqa: BLE001 - 名字取不到不影响删除本身
        pass
    with audit_service.guard(db, operator=operator, action="schedule.delete",
                             target_kind="schedule", target_id=str(task_id),
                             shop_id=shop_id, detail={"name": name}):
        result = schedule_service.delete(db, task_id, operator=operator)
    db.commit()
    audit_service.record(db, operator=operator, action="schedule.delete",
                         target_kind="schedule", target_id=str(task_id),
                         shop_id=shop_id,
                         detail={"name": name,
                                 "logsKept": result.get("logsKept") or 0})
    db.commit()
    return result
@router.get("/logs", summary="定时任务执行历史（最近 N 条）")
def schedule_logs(db: DbSession, operator: OperatorDep, taskId: str = "",
                  accountId: str | None = None, limit: int = 100) -> dict[str, Any]:
    return schedule_service.list_logs(db, task_id=taskId, account_id=accountId,
                                      limit=limit, operator=operator)
@router.post("/{task_id}/run", summary="立即执行一次（演练）")
def run_schedule(task_id: str, db: DbSession,
                 operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    task = schedule_service.get_schedule(db, task_id, operator=operator)
    account = account_service.get_account(db, task.account_id)
    if account is None:
        raise errors.not_found(f"账号 {task.account_id} 已不存在",
                               accountId=str(task.account_id))
    account_service.require_shop(db, account, task.shop_id)
    task_name = str(task.name or "")
    shop_id = str(task.shop_id or "")
    with audit_service.guard(db, operator=operator, action="schedule.run",
                             target_kind="schedule", target_id=str(task_id),
                             shop_id=shop_id, detail={"name": task_name}):
        result = schedule_service.execute(db, task, raise_on_error=True,
                                          with_results=True)
    db.commit()
    audit_service.record(db, operator=operator, action="schedule.run",
                         target_kind="schedule", target_id=str(task_id),
                         shop_id=shop_id,
                         detail={"name": task_name,
                                 "status": result.get("status") or "",
                                 "requested": result.get("requested") or 0,
                                 "selected": result.get("selected") or 0,
                                 "published": result.get("published") or 0,
                                 "failed": result.get("failed") or 0},
                         message=str(result.get("reason") or ""))
    db.commit()
    return result
