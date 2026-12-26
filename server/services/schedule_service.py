from __future__ import annotations
import json
import logging
import re
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from core import errors
from core.constants import (
    FREQUENCIES,
    SCHEDULE_MAX_ATTEMPTS_PER_DAY,
    SCHEDULE_MAX_RANGE_DAYS,
)
from core.utils import clean_text, now_ts
from models.account import Account
from models.operator import Operator
from models.schedule import Schedule
from services import account_service, operator_service
from services.account_service import get_account, require_shop
logger = logging.getLogger(__name__)
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NULL_CLEARS: dict[str, Any] = {
    "days": list,
    "weekdays": list,
    "dayOfMonth": list,
    "startDate": str,
    "endDate": str,
}
def valid_time(value: Any) -> str:
    match = _TIME.match(str(value or "").strip())
    if not match:
        raise errors.validation("时间须为 HH:MM，例如 09:30", field="time", value=value)
    return f"{int(match.group(1)):02d}:{match.group(2)}"
def valid_days(value: Any, low: int, high: int, field: str, label: str) -> list[int]:
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise errors.validation(f"{label}须为数组", field=field)
    days: list[int] = []
    for item in value:
        try:
            day = int(item)
        except (TypeError, ValueError):
            raise errors.validation(f"{label}含无效值：{item!r}", field=field) from None
        if not low <= day <= high:
            raise errors.validation(f"{label}必须在 {low} 到 {high} 之间",
                                    field=field, value=day)
        days.append(day)
    return sorted(set(days))
def valid_date(value: Any, field: str, label: str) -> str:
    text = str(value or "").strip()
    if not _DATE.fullmatch(text):
        raise errors.validation(f"{label}须为 YYYY-MM-DD，例如 2026-10-21",
                                field=field, value=text)
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise errors.validation(f"{label}不是有效日期：{text}", field=field) from None
def normalize(db: Session, raw: Mapping[str, Any], *, partial: bool = False,
              existing: Schedule | None = None) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if existing is not None:
        merged = {
            "name": existing.name,
            "enabled": bool(existing.enabled),
            "accountId": str(existing.account_id) if existing.account_id else "",
            "shopId": existing.shop_id,
            "template": existing.template_name,
            "targets": [dict(item) for item in (existing.targets or [])
                        if isinstance(item, Mapping)],
            "frequency": existing.frequency,
            "days": list(existing.days or []),
            "dayOfMonth": list(existing.day_of_month or []),
            "startDate": existing.start_date,
            "endDate": existing.end_date,
            "time": existing.time_of_day,
            "perRun": existing.per_run,
            "selectedProductIds": list(existing.selected_product_ids or []),
            "plannedRuns": existing.planned_runs,
            "claimOnly": bool(existing.claim_only),
        }
    provided = set(raw.keys())
    merged.update({key: value for key, value in raw.items() if value is not None})
    def pick(key: str, alias: str | None = None) -> Any:
        for name in (key, alias):
            if not name or name not in provided:
                continue
            value = raw[name]
            if value is None:
                if name in _NULL_CLEARS:
                    return _NULL_CLEARS[name]()
                continue
            return value
        return merged.get(key)
    account_raw = pick("accountId", "account")
    account_id = str(account_raw or "").strip()
    if not account_id:
        raise errors.validation("请选择定时发布用哪个账号", field="accountId")
    account = get_account(db, account_id)
    if account is None:
        raise errors.not_found(f"账号 {account_id} 不存在", accountId=account_id)
    targets_raw = pick("targets")
    targets: list[dict[str, str]] = []
    if isinstance(targets_raw, (list, tuple)):
        seen_shop_ids: set[str] = set()
        for item in targets_raw:
            if not isinstance(item, Mapping):
                continue
            target_shop = str(item.get("shopId") or "").strip()
            if not target_shop or not target_shop.isdigit():
                raise errors.validation("目标店铺无效", field="targets",
                                        value=target_shop)
            if target_shop in seen_shop_ids:
                continue
            seen_shop_ids.add(target_shop)
            targets.append({"shopId": target_shop,
                            "template": str(item.get("template") or "").strip()})
    shop_id = (targets[0]["shopId"] if targets
               else str(pick("shopId") or "").strip())
    if not shop_id:
        raise errors.validation("请选择定时发布到哪个店铺", field="shopId")
    if not shop_id.isdigit():
        raise errors.validation("shopId 必须是数字", field="shopId", value=shop_id)
    template = str(pick("template", "templateName") or "").strip()
    if targets:
        for target in targets:
            if not target["template"]:
                target["template"] = template
        template = targets[0]["template"] or template
    if not template and not partial:
        raise errors.validation("请选择用哪套定价模板", field="template")
    frequency = str(pick("frequency") or "daily").strip()
    if frequency not in FREQUENCIES:
        raise errors.validation("频率只能是仅一次 / 每天 / 每周 / 每月 / 日期区间",
                                field="frequency", value=frequency)
    per_run_raw = pick("perRun")
    if per_run_raw in (None, "") and not partial:
        raise errors.validation("每次发布数量不能为空", field="perRun")
    if per_run_raw in (None, ""):
        per_run = int(existing.per_run or 10) if existing is not None else 10
    else:
        try:
            per_run = int(per_run_raw)
        except (TypeError, ValueError):
            raise errors.validation("每次发布数量必须是整数", field="perRun") from None
        if not 1 <= per_run <= 2000:
            raise errors.validation("每次发布数量必须在 1 到 2000 之间",
                                    field="perRun", value=per_run)
    selected_raw = pick("selectedProductIds")
    selected_product_ids = list(dict.fromkeys(
        str(value).strip() for value in (selected_raw or []) if str(value).strip()))
    planned_raw = pick("plannedRuns")
    planned_runs = None if planned_raw in (None, "") else int(planned_raw)
    if selected_product_ids and planned_runs is None:
        raise errors.validation("选择商品后，请设置计划发布天数", field="plannedRuns")
    if selected_product_ids and len(selected_product_ids) > per_run * (planned_runs or 0):
        raise errors.validation(
            f"已选 {len(selected_product_ids)} 件，"
            f"但 {planned_runs} 天最多发布 {per_run * (planned_runs or 0)} 件",
            field="selectedProductIds")
    time_value = pick("time", "timeOfDay")
    if time_value in (None, "") and existing is None and not partial:
        raise errors.validation("执行时间不能为空", field="time")
    time_text = (valid_time(time_value) if time_value not in (None, "")
                 else (existing.time_of_day if existing is not None else "09:00"))
    days = valid_days(pick("days", "weekdays"), 1, 7, "days", "星期") \
        if frequency == "weekly" else []
    day_of_month = valid_days(pick("dayOfMonth"), 1, 31, "dayOfMonth", "日期") \
        if frequency == "monthly" else []
    if frequency == "weekly" and not days:
        raise errors.validation("每周发布需要选择至少一个星期几", field="days")
    if frequency == "monthly" and not day_of_month:
        raise errors.validation("每月发布需要选择至少一个日期", field="dayOfMonth")
    start_date = end_date = ""
    if frequency == "once":
        start_date = valid_date(pick("startDate"), "startDate", "执行日期")
    if frequency == "range":
        start_date = valid_date(pick("startDate"), "startDate", "开始日期")
        end_date = valid_date(pick("endDate"), "endDate", "结束日期")
        if end_date < start_date:
            raise errors.unprocessable("结束日期不能早于开始日期",
                                       startDate=start_date, endDate=end_date)
        span = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days + 1
        if span > SCHEDULE_MAX_RANGE_DAYS:
            raise errors.unprocessable(
                f"指定日期最多 {SCHEDULE_MAX_RANGE_DAYS} 天，当前是 {span} 天",
                startDate=start_date, endDate=end_date, span=span)
    _now = datetime.now()
    _today_iso = _now.date().isoformat()
    _now_hm = _now.strftime("%H:%M")
    _check_time = (not partial) or ("time" in raw) or ("startDate" in raw)
    if _check_time:
        if frequency == "once" and start_date and start_date < _today_iso:
            raise errors.validation("执行日期不能早于今天", field="startDate",
                                    value=start_date)
        if frequency == "range" and start_date and start_date < _today_iso:
            raise errors.validation("开始日期不能早于今天", field="startDate",
                                    value=start_date)
        if frequency == "once" and start_date == _today_iso and time_text < _now_hm:
            raise errors.validation(
                f"执行时间不能早于当前时间 {_now_hm}", field="time", value=time_text)
    name = clean_text(pick("name") or "", 120)
    if len(name) > 120:
        raise errors.validation("任务名不能超过 120 个字符", field="name")
    if not name:
        name = f"{account.name} 定时发布"
    enabled_raw = pick("enabled")
    enabled = bool(existing.enabled) if (enabled_raw is None and existing) else bool(
        True if enabled_raw is None else enabled_raw)
    return {
        "name": name,
        "enabled": enabled,
        "account_id": account.id,
        "shop_id": shop_id,
        "template_name": template,
        "targets": targets or None,
        "frequency": frequency,
        "days": days,
        "day_of_month": day_of_month,
        "weekdays": days,
        "start_date": start_date,
        "end_date": end_date,
        "time_of_day": time_text,
        "per_run": per_run,
        "selected_product_ids": selected_product_ids or None,
        "planned_runs": planned_runs,
        "claim_only": bool(pick("claimOnly") if "claimOnly" in provided else
                           (existing.claim_only if existing else False)),
    }
def is_scheduled_day(task: Mapping[str, Any], day: date) -> bool:
    frequency = task.get("frequency")
    if frequency == "once":
        return bool(str(task.get("startDate") or "")) \
            and day.isoformat() == str(task.get("startDate"))
    if frequency == "daily":
        return True
    if frequency == "weekly":
        return day.isoweekday() in (task.get("days") or [])
    if frequency == "monthly":
        return day.day in (task.get("dayOfMonth") or [])
    if frequency == "range":
        start = str(task.get("startDate") or "")
        end = str(task.get("endDate") or "")
        return bool(start and end) and start <= day.isoformat() <= end
    return False
def next_due(task: Mapping[str, Any], now: datetime) -> datetime | None:
    if not task.get("enabled", True):
        return None
    raw = str(task.get("time") or "09:00")
    hour, minute = (int(part) for part in raw.split(":"))
    for offset in range(0, 366):
        day = (now + timedelta(days=offset)).date()
        if not is_scheduled_day(task, day):
            continue
        moment = datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute)
        if moment > now:
            return moment
    return None
def is_due(task: Mapping[str, Any], now: datetime) -> bool:
    if not task.get("enabled", True):
        return False
    today = now.date().isoformat()
    if str(task.get("lastRunDate") or "") == today:
        return False
    if not is_scheduled_day(task, now.date()):
        return False
    hour, minute = (int(part) for part in str(task.get("time") or "09:00").split(":"))
    return (now.hour, now.minute) >= (hour, minute)
def attempts_today(task: Mapping[str, Any], now: datetime) -> int:
    if str(task.get("attemptDate") or "") != now.date().isoformat():
        return 0
    return int(task.get("attempts") or 0)
def should_run(task: Mapping[str, Any], now: datetime) -> bool:
    return is_due(task, now) and attempts_today(task, now) < SCHEDULE_MAX_ATTEMPTS_PER_DAY
def due_tasks(db: Session, now: datetime | None = None) -> list[Schedule]:
    moment = now or datetime.now()
    rows = db.query(Schedule).filter(Schedule.enabled.is_(True)).all()
    return [row for row in rows if should_run(as_dict(row), moment)]
def as_dict(row: Schedule) -> dict[str, Any]:
    return {
        "name": row.name,
        "enabled": bool(row.enabled),
        "frequency": row.frequency,
        "days": list(row.days or []),
        "dayOfMonth": list(row.day_of_month or []),
        "startDate": row.start_date or "",
        "endDate": row.end_date or "",
        "time": row.time_of_day,
        "perRun": int(row.per_run or 0),
        "selectedProductIds": list(row.selected_product_ids or []),
        "plannedRuns": row.planned_runs,
        "completed": bool(row.completed),
        "lastRunDate": row.last_run_date or "",
        "attemptDate": row.attempt_date or "",
        "attempts": int(row.attempts or 0),
        "claimOnly": bool(row.claim_only),
    }
def serialize(row: Schedule, *, account_name: str = "", shop_name: str = "") -> dict[str, Any]:
    due = next_due(as_dict(row), datetime.now())
    return {
        "id": row.id,
        "name": row.name,
        "enabled": bool(row.enabled),
        "accountId": str(row.account_id) if row.account_id else None,
        "account": account_name,
        "shopId": row.shop_id,
        "shopName": shop_name,
        "template": row.template_name,
        "targets": targets_of(row),
        "frequency": row.frequency,
        "days": list(row.days or []),
        "dayOfMonth": list(row.day_of_month or []),
        "startDate": row.start_date or "",
        "endDate": row.end_date or "",
        "time": row.time_of_day,
        "perRun": int(row.per_run or 0),
        "selectedProductIds": list(row.selected_product_ids or []),
        "plannedRuns": row.planned_runs,
        "completed": bool(row.completed),
        "claimOnly": bool(row.claim_only),
        "lastRunDate": row.last_run_date or "",
        "attemptDate": row.attempt_date or "",
        "attempts": int(row.attempts or 0),
        "nextDueAt": (due.timestamp() if due else None),
        "nextDueText": (due.strftime("%Y-%m-%d %H:%M") if due else "已停用"),
        "createdAt": row.created_at,
        "updatedAt": row.updated_at,
        "lastResult": row.last_result if isinstance(row.last_result, dict) else {},
        "running": task_running(row.id),
    }
def targets_of(row: Schedule) -> list[dict[str, str]]:
    stored = row.targets if isinstance(row.targets, list) else []
    items: list[dict[str, str]] = []
    for entry in stored:
        if not isinstance(entry, Mapping):
            continue
        shop = str(entry.get("shopId") or "").strip()
        if not shop:
            continue
        items.append({"shopId": shop,
                      "template": str(entry.get("template") or "").strip()})
    if items:
        return items
    if str(row.shop_id or "").strip():
        return [{"shopId": str(row.shop_id),
                 "template": str(row.template_name or "").strip()}]
    return []
def _shop_name_of(db: Session, account: Account | None, shop_id: str) -> str:
    if account is None:
        return ""
    from services.account_service import cached_shops
    for shop in cached_shops(account):
        if str(shop.get("shopId")) == str(shop_id):
            return str(shop.get("name") or "")
    return ""
LOG_LIMIT_DEFAULT = 100
LOG_LIMIT_MAX = 2000
LOG_RETAIN = 500
def record_log(db: Session, task: Schedule, summary: Mapping[str, Any],
               *, moment: datetime | None = None) -> None:
    from models.schedule_log import ScheduleLog
    entry = ScheduleLog(
        task_id=str(task.id),
        task_name=str(task.name or ""),
        account_id=task.account_id,
        owner_operator_id=task.owner_operator_id,
        status=str(summary.get("status") or ""),
        reason=str(summary.get("reason") or "")[:500],
        requested=int(summary.get("requested") or 0),
        selected=int(summary.get("selected") or 0),
        published=int(summary.get("published") or 0),
        failed=int(summary.get("failed") or 0),
        summary=json.dumps({key: value for key, value in summary.items()
                            if key != "results"}, ensure_ascii=False, default=str),
        at=float(moment.timestamp()) if moment else now_ts(),
    )
    db.add(entry)
    db.flush()
    rows = (db.query(ScheduleLog.id)
            .filter(ScheduleLog.task_id == str(task.id))
            .order_by(ScheduleLog.at.desc())
            .offset(LOG_RETAIN).all())
    if rows:
        db.query(ScheduleLog).filter(
            ScheduleLog.id.in_([row[0] for row in rows])).delete(synchronize_session=False)
        db.flush()
def list_logs(db: Session, *, task_id: str = "", account_id: Any = None,
              limit: Any = LOG_LIMIT_DEFAULT,
              operator: Operator | None = None) -> dict[str, Any]:
    from models.schedule_log import ScheduleLog
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = LOG_LIMIT_DEFAULT
    count = max(1, min(LOG_LIMIT_MAX, count))
    query = db.query(ScheduleLog)
    task_text = str(task_id or "").strip()
    if task_text:
        get_schedule(db, task_text, operator=operator)
        query = query.filter(ScheduleLog.task_id == task_text)
    if account_id not in (None, ""):
        text = str(account_id).strip()
        if text.isdigit():
            _assert_operator_account_access(db, int(text), operator)
            query = query.filter(ScheduleLog.account_id == int(text))
        else:
            query = query.filter(ScheduleLog.account_id == -1)
    elif not task_text:
        visible = _visible_account_ids(db, operator)
        if visible is not None:
            query = query.filter(ScheduleLog.account_id.in_(visible or [-1]))
    if operator is not None and not _is_global_operator(operator):
        query = query.filter(ScheduleLog.owner_operator_id == operator.id)
    total = query.count()
    rows = (query.order_by(ScheduleLog.at.desc(), ScheduleLog.id.desc())
            .limit(count).all())
    return {
        "items": [{
            "id": row.id,
            "taskId": row.task_id,
            "taskName": row.task_name,
            "accountId": str(row.account_id) if row.account_id else None,
            "status": row.status,
            "reason": row.reason,
            "requested": row.requested,
            "selected": row.selected,
            "published": row.published,
            "failed": row.failed,
            "submitted": _log_summary(row.summary).get("submitted", 0),
            "at": row.at,
        } for row in rows],
        "total": total,
        "limit": count,
    }
def _is_global_operator(operator: Operator | None) -> bool:
    return (operator is None
            or operator_service.role_of(operator) in {
                operator_service.ROLE_ADMIN, operator_service.ROLE_TEACHER})
def _assert_operator_account_access(db: Session, account_id: Any,
                                    operator: Operator | None) -> None:
    if operator is None or _is_global_operator(operator):
        return
    try:
        account_pk = int(str(account_id))
    except (TypeError, ValueError):
        raise errors.not_found(f"账号 {account_id} 不存在", accountId=str(account_id)) from None
    if not account_service.has_account_access(db, account_pk, operator.id):
        raise errors.AppError(errors.FORBIDDEN, "无权访问其他学员的定时任务", status=403)
def _assert_member_schedule_mode(operator: Operator | None,
                                 claim_only: bool) -> None:
    if (operator is not None
            and operator_service.role_of(operator) == operator_service.ROLE_MEMBER
            and claim_only):
        raise errors.forbidden("学员定时任务不能使用认领模式，请关闭 claimOnly")
def _guard_restricted_groups(db: Session, operator: Operator | None,
                             product_ids: Any, *, action: str) -> None:
    from models.product import Product
    from services import group_access
    if group_access.may_access_restricted(operator):
        return
    ids: list[int] = []
    for value in (product_ids or []):
        try:
            ids.append(int(str(value).strip()))
        except (TypeError, ValueError):
            continue
    if not ids:
        return
    rows = (db.query(Product.group_id)
            .filter(Product.id.in_(ids), Product.group_id.isnot(None))
            .distinct().all())
    group_access.guard_products(db, operator, [row[0] for row in rows],
                                action=action)
def _assert_schedule_owner(row: Schedule, operator: Operator | None) -> None:
    if _is_global_operator(operator):
        return
    if row.owner_operator_id != operator.id:
        raise errors.not_found(f"定时任务 {row.id} 不存在", taskId=str(row.id))
def _visible_account_ids(db: Session, operator: Operator | None) -> list[int] | None:
    if _is_global_operator(operator):
        return None
    return account_service.visible_account_ids_for_member(db, operator.id)
def list_schedules(db: Session, *, account_id: Any = None,
                   enabled: bool | None = None,
                   operator: Operator | None = None) -> dict[str, Any]:
    query = db.query(Schedule)
    if account_id not in (None, ""):
        text = str(account_id)
        if text.isdigit():
            _assert_operator_account_access(db, int(text), operator)
            query = query.filter(Schedule.account_id == int(text))
        else:
            query = query.filter(Schedule.account_id == -1)
    else:
        visible = _visible_account_ids(db, operator)
        if visible is not None:
            query = query.filter(Schedule.account_id.in_(visible or [-1]))
    if operator is not None and not _is_global_operator(operator):
        query = query.filter(Schedule.owner_operator_id == operator.id)
    if enabled is not None:
        query = query.filter(Schedule.enabled.is_(bool(enabled)))
    rows = query.order_by(Schedule.created_at.asc()).all()
    accounts = {row.id: row for row in db.query(Account).all()}
    items = []
    for row in rows:
        account = accounts.get(row.account_id)
        items.append(serialize(row, account_name=account.name if account else "",
                              shop_name=_shop_name_of(db, account, row.shop_id)))
    from services.miaoshou import UPSTREAM_PACE_SECONDS
    return {
        "items": items,
        "total": len(items),
        "serverTime": now_ts(),
        "tickSeconds": SCAN_INTERVAL_SECONDS,
        "paceSeconds": UPSTREAM_PACE_SECONDS,
        "running": _scheduler_alive(),
    }
SCAN_INTERVAL_SECONDS = 60
_scheduler_heartbeat = {"at": 0.0}
_running_tasks: dict[str, float] = {}
RUNNING_MARK_TTL_SECONDS = 3600.0
def mark_task_running(task_id: str) -> None:
    _running_tasks[str(task_id)] = now_ts()
def clear_task_running(task_id: str) -> None:
    _running_tasks.pop(str(task_id), None)
def task_running(task_id: str) -> bool:
    started = _running_tasks.get(str(task_id))
    if started is None:
        return False
    if now_ts() - started > RUNNING_MARK_TTL_SECONDS:
        _running_tasks.pop(str(task_id), None)
        return False
    return True
def mark_scheduler_tick() -> None:
    import time
    _scheduler_heartbeat["at"] = time.time()
def _scheduler_alive() -> bool:
    import time
    last = _scheduler_heartbeat["at"]
    if not last:
        return False
    return (time.time() - last) < SCAN_INTERVAL_SECONDS * 3
def get_schedule(db: Session, task_id: str,
                 operator: Operator | None = None) -> Schedule:
    row = db.query(Schedule).filter(Schedule.id == str(task_id)).one_or_none()
    if row is None:
        raise errors.not_found(f"定时任务 {task_id} 不存在", taskId=str(task_id))
    _assert_operator_account_access(db, row.account_id, operator)
    _assert_schedule_owner(row, operator)
    return row
def _verify_shop(db: Session, account_id: int | None, shop_id: str) -> None:
    if account_id is None:
        return
    account = get_account(db, account_id)
    if account is None:
        raise errors.not_found(f"账号 {account_id} 不存在", accountId=str(account_id))
    require_shop(db, account, shop_id)
def _verify_template(db: Session, template: str, *, required: bool = False,
                     operator_id: int | None = None) -> None:
    from services import setting_service
    if not str(template or "").strip():
        if required:
            raise errors.validation("请选择用哪套定价模板", field="template")
        return
    if template not in setting_service.price_templates(db, operator_id=operator_id):
        raise errors.not_found(f"定价模板「{template}」不存在", template=template)
def create(db: Session, payload: Mapping[str, Any],
           operator: Operator | None = None) -> dict[str, Any]:
    fields = normalize(db, payload)
    _assert_operator_account_access(db, fields["account_id"], operator)
    _assert_member_schedule_mode(operator, fields["claim_only"])
    if not fields["selected_product_ids"]:
        raise errors.validation("请至少选择一件要发布的仓库商品", field="selectedProductIds")
    _guard_restricted_groups(db, operator, fields["selected_product_ids"],
                             action="排进定时任务")
    eligible = pick_products(
        db, account_id=fields["account_id"], count=len(fields["selected_product_ids"]),
        claim_only=fields["claim_only"], operator_id=operator.id if operator else None,
        selected_product_ids=fields["selected_product_ids"],
        auto_claim=True)
    if len(eligible) != len(fields["selected_product_ids"]):
        raise errors.validation("部分所选商品不可用于该账号发布，请刷新商品列表后重选",
                                field="selectedProductIds")
    _verify_template(db, fields["template_name"], required=True,
                     operator_id=operator.id if operator else None)
    _verify_shop(db, fields["account_id"], fields["shop_id"])
    for target in (fields.get("targets") or []):
        if str(target.get("shopId") or "") != str(fields["shop_id"]):
            _verify_shop(db, fields["account_id"], target["shopId"])
    row = Schedule(id=f"task-{uuid.uuid4().hex[:12]}", created_at=now_ts(),
                   updated_at=now_ts(),
                   last_run_date="", attempt_date="", attempts=0,
                   next_due_at=None, last_result={},
                   owner_operator_id=(operator.id if operator is not None else None))
    for key, value in fields.items():
        setattr(row, key, value)
    row.completed = False
    due = next_due(as_dict(row), datetime.now())
    row.next_due_at = due.timestamp() if due else None
    db.add(row)
    db.flush()
    account = get_account(db, row.account_id)
    return {"task": serialize(row, account_name=account.name if account else "",
                             shop_name=_shop_name_of(db, account, row.shop_id))}
def update(db: Session, task_id: str, payload: Mapping[str, Any],
           operator: Operator | None = None) -> dict[str, Any]:
    if not payload:
        raise errors.validation("请求体不能为空，请至少提供一个要修改的字段")
    row = get_schedule(db, task_id, operator=operator)
    fields = normalize(db, payload, partial=True, existing=row)
    _assert_operator_account_access(db, fields["account_id"], operator)
    _assert_member_schedule_mode(operator, fields["claim_only"])
    _verify_template(db, fields["template_name"],
                     operator_id=operator.id if operator else None)
    if payload.get("selectedProductIds"):
        _guard_restricted_groups(db, operator, fields["selected_product_ids"],
                                 action="排进定时任务")
    _verify_shop(db, fields["account_id"], fields["shop_id"])
    for target in (fields.get("targets") or []):
        if str(target.get("shopId") or "") != str(fields["shop_id"]):
            _verify_shop(db, fields["account_id"], target["shopId"])
    for key, value in fields.items():
        setattr(row, key, value)
    if payload.get("enabled") is True or "selectedProductIds" in payload:
        row.completed = False
    if "selectedProductIds" in payload:
        row.completed_runs = 0
    due = next_due(as_dict(row), datetime.now())
    row.next_due_at = due.timestamp() if due else None
    row.updated_at = now_ts()
    db.flush()
    account = get_account(db, row.account_id)
    return {"task": serialize(row, account_name=account.name if account else "",
                             shop_name=_shop_name_of(db, account, row.shop_id))}
def delete(db: Session, task_id: str,
           operator: Operator | None = None) -> dict[str, Any]:
    from models.publish_log import PublishLog
    row = get_schedule(db, task_id, operator=operator)
    kept = db.query(PublishLog).filter(PublishLog.schedule_id == row.id).update(
        {PublishLog.schedule_id: None}, synchronize_session=False)
    db.delete(row)
    db.flush()
    return {"deleted": True, "id": str(task_id), "logsKept": int(kept or 0)}
def note_result(db: Session, task_id: str, *, success: bool, result: dict[str, Any],
                moment: datetime | None = None) -> Schedule:
    row = get_schedule(db, task_id)
    today = (moment or datetime.now()).date().isoformat()
    if success:
        row.last_run_date = today
        row.attempt_date = today
        row.attempts = 0
    else:
        if (row.attempt_date or "") != today:
            row.attempt_date = today
            row.attempts = 0
        row.attempts = int(row.attempts or 0) + 1
    row.last_result = {**result, "at": now_ts()}
    row.last_run_at = now_ts()
    due = next_due(as_dict(row), moment or datetime.now())
    row.next_due_at = due.timestamp() if due else None
    row.updated_at = now_ts()
    db.flush()
    return row
def _auto_claim_for_member(db: Session, operator_id: int,
                           product_ids: list[int]) -> None:
    from models.product import Product
    from models.product_claim import ProductClaim
    if not product_ids:
        return
    claimable = {
        row[0] for row in
        db.query(Product.id)
        .filter(Product.id.in_(product_ids),
                Product.deleted_at.is_(None),
                Product.automation_result.is_(False),
                Product.status != "archived")
        .all()
    }
    if not claimable:
        return
    existing = {
        row[0] for row in
        db.query(ProductClaim.product_id)
        .filter(ProductClaim.owner_operator_id == operator_id,
                ProductClaim.product_id.in_(claimable))
        .all()
    }
    for product_id in sorted(claimable - existing):
        try:
            with db.begin_nested():
                db.add(ProductClaim(product_id=product_id,
                                    owner_operator_id=operator_id))
                db.flush()
        except IntegrityError:
            continue
def pick_products(db: Session, *, account_id: int | None, count: int,
                  template: str = "", claim_only: bool = False,
                  operator_id: int | None = None,
                  selected_product_ids: list[str] | None = None,
                  run_index: int = 0,
                  auto_claim: bool = False
                  ) -> list[dict[str, Any]]:
    from models.product import Product
    from models.product_claim import ProductClaim
    query = db.query(Product).filter(Product.deleted_at.is_(None))
    numeric_ids: list[int] = []
    if selected_product_ids is not None:
        start = max(run_index, 0) * count
        ids = selected_product_ids[start:start + count]
        if not ids:
            return []
        for value in ids:
            try:
                numeric_ids.append(int(str(value).strip()))
            except (TypeError, ValueError):
                continue
        if not numeric_ids:
            return []
        query = query.filter(Product.id.in_(numeric_ids))
    operator = (operator_service.get(db, operator_id)
                if operator_id is not None else None)
    if (operator is not None
            and operator_service.role_of(operator) == operator_service.ROLE_MEMBER):
        if claim_only:
            raise errors.AppError(errors.FORBIDDEN,
                                  "学员定时任务只能发布已认领的成品商品",
                                  status=403)
        _assert_operator_account_access(db, account_id, operator)
        if auto_claim and numeric_ids:
            _auto_claim_for_member(db, operator.id, numeric_ids)
        claimed_ids = (db.query(ProductClaim.product_id)
                       .filter(ProductClaim.owner_operator_id == operator.id,
                               ProductClaim.status == "claimed"))
        query = query.filter(Product.id.in_(claimed_ids),
                             Product.automation_result.is_(False),
                             Product.status != "archived")
    else:
        explicit = bool(selected_product_ids)
        if not claim_only and not explicit:
            query = query.filter(Product.status != "published")
    published = _published_identities(db, account_id, operator_id)
    skip_published = not (selected_product_ids is not None
                          and len(selected_product_ids) > 0)
    picked: list[dict[str, Any]] = []
    page_size = max(count * 4, 50)
    offset = 0
    while len(picked) < count:
        batch = (query.order_by(Product.saved_at.desc())
                 .limit(page_size).offset(offset).all())
        if not batch:
            break
        offset += page_size
        for row in batch:
            if skip_published:
                if str(row.detail_id) in published["detail_ids"]:
                    continue
                if str(row.warehouse_key) in published["keys"]:
                    continue
            picked.append({
                "id": row.id,
                "detailId": row.detail_id,
                "shopId": row.shop_id,
                "warehouseKey": row.warehouse_key,
                "title": row.title or "",
                "payload": row.payload if isinstance(row.payload, dict) else {},
            })
            if len(picked) >= count:
                break
        if offset > 100000:
            break
    return picked
def _published_identities(db: Session, account_id: int | None,
                          operator_id: int | None) -> dict[str, set[str]]:
    from models.publish_log import PublishLog
    query = db.query(PublishLog).filter(PublishLog.status.in_(("success", "processing")))
    if account_id is not None:
        query = query.filter(PublishLog.account_id == account_id)
    query = query.filter(PublishLog.operator_id == operator_id)
    detail_ids: set[str] = set()
    keys: set[str] = set()
    for row in query.all():
        if row.detail_id:
            detail_ids.add(str(row.detail_id))
        if row.warehouse_key:
            keys.add(str(row.warehouse_key))
    return {"detail_ids": detail_ids, "keys": keys}
RUN_EMPTY = "empty"
RUN_OK = "ok"
RUN_SUBMITTED = "submitted"
RUN_PARTIAL = "partial"
RUN_FAILED = "failed"
def _count(value: Any) -> int:
    if isinstance(value, (list, tuple, set)):
        return len(value)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
def run_status(*, selected: int, published: int, failed: int, submitted: int = 0,
               error: str = "") -> str:
    if error:
        return RUN_FAILED
    if int(selected) <= 0:
        return RUN_EMPTY
    if int(submitted) > 0:
        return RUN_PARTIAL if int(failed) > 0 else RUN_SUBMITTED
    if int(published) <= 0:
        return RUN_FAILED
    if int(failed) > 0 or int(published) < int(selected):
        return RUN_PARTIAL
    return RUN_OK
def _default_reason(status: str, *, requested: int, selected: int,
                    published: int, failed: int, submitted: int = 0,
                    account_has_products: bool | None = None,
                    warehouse_empty: bool | None = None) -> str:
    if status == RUN_EMPTY:
        if warehouse_empty:
            return "仓库是空的，先去采集箱处理商品"
        if account_has_products is False:
            return "仓库里没有属于这个账号的商品，检查任务的账号设置"
        return "这个账号在仓库里没有可发布的新商品（都已发布过）"
    if status == RUN_OK:
        return ""
    if status == RUN_SUBMITTED:
        return f"已提交 {submitted} 件，等待平台回执；请在发布记录中刷新核对"
    if status == RUN_PARTIAL:
        return (f"计划 {requested} 件，实际选中 {selected} 件，"
                f"成功 {published} 件，待回执 {submitted} 件，失败 {failed} 件")
    return f"选中 {selected} 件全部发布失败"
def summarize(*, task_id: str, requested: int, selected: int, published: int,
              failures: int = 0, submitted: int = 0, reason: str = "",
              results: list[dict[str, Any]] | None = None,
              error: str = "",
              account_has_products: bool | None = None,
              warehouse_empty: bool | None = None) -> dict[str, Any]:
    requested = max(int(requested), 0)
    selected = max(int(selected), 0)
    published = min(max(int(published), 0), selected)
    submitted = min(max(int(submitted), 0), selected - published)
    if error:
        failed = selected
        status = run_status(selected=selected, published=published, failed=failed,
                            error=error)
        reason = reason or error
    else:
        raw_failed = max(int(failures), selected - published - submitted, 0)
        failed = min(raw_failed, selected) if selected else 0
        status = run_status(selected=selected, published=published, failed=failed,
                            submitted=submitted)
        if not reason:
            reason = _default_reason(status, requested=requested, selected=selected,
                                     published=published, failed=failed, submitted=submitted,
                                     account_has_products=account_has_products,
                                     warehouse_empty=warehouse_empty)
    return {
        "taskId": str(task_id),
        "status": status,
        "requested": requested,
        "selected": selected,
        "published": published,
        "submitted": submitted,
        "failed": failed,
        "count": published,
        "reason": reason,
        "results": list(results or []),
        "at": None,
    }
def _results_of(outcome: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    records = outcome.get("records")
    items = records.get("items") if isinstance(records, Mapping) else None
    for item in items or []:
        if not isinstance(item, Mapping):
            continue
        rows.append({"logId": item.get("logId"), "detailId": item.get("detailId"),
                     "status": item.get("status") or "processing",
                     "title": item.get("title"), "reason": item.get("reason") or ""})
    for failure in outcome.get("failures") or []:
        if not isinstance(failure, Mapping):
            continue
        rows.append({"detailId": failure.get("detailId"), "status": "failed",
                     "reason": failure.get("reason")})
    return rows
def _log_summary(value: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
def _publish_summary(outcome: Mapping[str, Any], *, task: Schedule, requested: int,
                     selected: int, batch_id: str, with_results: bool) -> dict[str, Any]:
    records = outcome.get("records")
    items = records.get("items") if isinstance(records, Mapping) else []
    items = [item for item in items or [] if isinstance(item, Mapping)]
    claim_only = bool(task.claim_only)
    published = (_count(outcome.get("claimed")) if claim_only else
                 sum(item.get("status") == "success" for item in items))
    submitted = (0 if claim_only else
                 sum(item.get("status") == "processing" for item in items)
                 if items else _count(outcome.get("published")))
    failures = _count(outcome.get("failures"))
    summary = summarize(
        task_id=str(task.id), requested=requested, selected=selected,
        published=published, submitted=submitted,
        failures=failures + sum(item.get("status") in {"fail", "cancel"} for item in items),
        results=_results_of(outcome) if with_results else [])
    if not claim_only:
        summary.update({
            "batchId": batch_id,
            "submissionFailures": failures,
            "publishStatuses": {str(item["logId"]): str(item.get("status") or "processing")
                                for item in items if item.get("logId") is not None},
        })
    return summary
def _apply_receipt(summary: dict[str, Any], log: Any) -> dict[str, Any] | None:
    statuses = summary.get("publishStatuses")
    if (summary.get("batchId") != log.batch_id or not isinstance(statuses, dict)
            or str(log.id) not in statuses):
        return None
    statuses = {**statuses, str(log.id): log.status}
    result = summarize(
        task_id=str(summary.get("taskId") or ""), requested=int(summary.get("requested") or 0),
        selected=int(summary.get("selected") or 0),
        published=sum(status == "success" for status in statuses.values()),
        submitted=sum(status == "processing" for status in statuses.values()),
        failures=int(summary.get("submissionFailures") or 0)
        + sum(status in {"fail", "cancel"} for status in statuses.values()),
        results=[{**item, "status": log.status, "reason": str(log.reason or "")}
                 if str(item.get("logId")) == str(log.id) else item
                 for item in summary.get("results") or []],
    )
    return {**summary, **result, "at": summary.get("at"), "publishStatuses": statuses}
def reconcile_publish_log(db: Session, log: Any) -> bool:
    if log.status not in {"success", "fail", "cancel"} or not log.schedule_id:
        return False
    from models.schedule_log import ScheduleLog
    changed = False
    completed_run_index: int | None = None
    rows = (db.query(ScheduleLog).filter(
        ScheduleLog.task_id == log.schedule_id,
        ScheduleLog.account_id == log.account_id,
        ScheduleLog.owner_operator_id == log.operator_id,
    ).order_by(ScheduleLog.at.desc()).limit(LOG_RETAIN).all())
    for row in rows:
        result = _apply_receipt(_log_summary(row.summary), log)
        if result is None:
            continue
        row.status = result["status"]
        row.reason = str(result["reason"])[:500]
        row.published = result["published"]
        row.failed = result["failed"]
        row.summary = json.dumps(result, ensure_ascii=False, default=str)
        changed = True
        if result["status"] == RUN_OK and "scheduledRunIndex" in result:
            completed_run_index = int(result["scheduledRunIndex"])
        break
    task = db.query(Schedule).filter(
        Schedule.id == log.schedule_id,
        Schedule.account_id == log.account_id,
        Schedule.owner_operator_id == log.operator_id,
    ).one_or_none()
    if task is not None and isinstance(task.last_result, dict):
        result = _apply_receipt(task.last_result, log)
        if result is not None:
            task.last_result = result
            changed = True
            if result["status"] == RUN_OK and "scheduledRunIndex" in result:
                completed_run_index = int(result["scheduledRunIndex"])
    if (task is not None and completed_run_index is not None
            and task.selected_product_ids and task.planned_runs
            and completed_run_index == int(task.completed_runs or 0)):
        task.completed_runs = int(task.completed_runs or 0) + 1
        if task.completed_runs >= int(task.planned_runs):
            task.enabled = False
            task.completed = True
        task.updated_at = now_ts()
        changed = True
    return changed
def _store(db: Session, task: Schedule, summary: dict[str, Any],
           *, moment: datetime | None = None) -> dict[str, Any]:
    saved = note_result(db, str(task.id), moment=moment,
                        success=summary["status"] in (RUN_OK, RUN_SUBMITTED),
                        result=summary)
    summary["at"] = (saved.last_result or {}).get("at")
    try:
        record_log(db, task, summary, moment=moment)
    except Exception:  # noqa: BLE001
        logger.warning("写入定时任务执行历史失败 taskId=%s", task.id, exc_info=True)
    if (task.selected_product_ids and task.planned_runs
            and summary.get("selected", 0) > 0
            and summary.get("status") == RUN_OK):
        task.completed_runs = int(task.completed_runs or 0) + 1
        if task.completed_runs >= int(task.planned_runs):
            task.enabled = False
            task.completed = True
            task.updated_at = now_ts()
    return summary
@contextmanager
def _batch_guard():
    from services import word_service
    word_service.mark_building(True)
    try:
        yield
    finally:
        word_service.mark_building(False)
def _pending_receipt_log(db: Session, task: Schedule) -> Any | None:
    from models.publish_log import PublishLog
    from services import publish_service
    query = db.query(PublishLog).filter(
        PublishLog.account_id == task.account_id,
        PublishLog.schedule_id == str(task.id),
        PublishLog.status == "processing",
    )
    owner = task.owner_operator_id
    query = (query.filter(PublishLog.operator_id.is_(None)) if owner is None
             else query.filter(PublishLog.operator_id == owner))
    for row in query.order_by(PublishLog.id.desc()).all():
        if publish_service._is_claim_only_log(db, row):
            continue
        return row
    return None
def _store_waiting(db: Session, task: Schedule, *, requested: int, pending: Any,
                   moment: datetime | None = None) -> dict[str, Any]:
    summary = summarize(task_id=str(task.id), requested=requested, selected=0,
                        published=0, submitted=0)
    summary["status"] = RUN_SUBMITTED
    summary["reason"] = "上一轮发布还在等平台回执，本轮只等待（不计入失败次数）"
    summary["pendingLogId"] = str(getattr(pending, "id", "") or "")
    summary["pendingDetailId"] = str(getattr(pending, "detail_id", "") or "")
    summary["pendingRequestedAt"] = (getattr(pending, "last_requested_at", None)
                                     or getattr(pending, "requested_at", None))
    summary["at"] = now_ts()
    task.last_result = dict(summary)
    due = next_due(as_dict(task), datetime.now())
    task.next_due_at = due.timestamp() if due else None
    task.updated_at = now_ts()
    db.flush()
    return summary
def execute(db: Session, task: Schedule, *, raise_on_error: bool = False,
            with_results: bool = False, moment: datetime | None = None
            ) -> dict[str, Any]:
    from services import setting_service
    if setting_service.is_read_only(db):
        return {
            "status": RUN_EMPTY,
            "reason": "当前是只读模式，定时发布不会执行",
            "requested": int(task.per_run or 10),
            "selected": 0, "published": 0, "claimed": 0, "failed": 0,
            "failures": [], "results": [],
        }
    mark_task_running(str(task.id))
    try:
        with _batch_guard():
            return _execute_locked(db, task, raise_on_error=raise_on_error,
                                   with_results=with_results, moment=moment)
    finally:
        clear_task_running(str(task.id))
def _execute_locked(db: Session, task: Schedule, *, raise_on_error: bool = False,
                    with_results: bool = False, moment: datetime | None = None
                    ) -> dict[str, Any]:
    from services import account_service, publish_service
    requested = int(task.per_run or 10)
    selected = 0
    member_owner = False
    batch_id = f"sched-{uuid.uuid4().hex[:20]}"
    try:
        pending_targets = targets_of(task)
        if pending_targets:
            from models.account import Account
            account_row = (db.query(Account)
                           .filter(Account.id == task.account_id).one_or_none())
            if account_row is not None:
                for target in pending_targets:
                    account_service.require_shop(db, account_row, target["shopId"])
        if task.owner_operator_id is not None:
            owner = operator_service.get(db, task.owner_operator_id)
            member_owner = (
                operator_service.role_of(owner) == operator_service.ROLE_MEMBER)
            if member_owner and not owner.enabled:
                raise errors.forbidden(
                    "定时任务创建者已停用，后台定时发布已暂停")
            if (member_owner and not account_service.has_account_access(
                    db, task.account_id, owner.id)):
                raise errors.AppError(errors.FORBIDDEN,
                                      "定时任务创建者已无法访问所选妙手账号",
                                      status=403)
        pending = _pending_receipt_log(db, task)
        if pending is not None:
            return _store_waiting(db, task, requested=requested,
                                  pending=pending, moment=moment)
        items = pick_products(db, account_id=task.account_id, count=requested,
                              template=str(task.template_name or ""),
                              claim_only=bool(task.claim_only),
                              operator_id=task.owner_operator_id,
                              selected_product_ids=(list(task.selected_product_ids)
                                                    if task.selected_product_ids else None),
                              run_index=int(task.completed_runs or 0))
        selected = len(items)
        if not items:
            if task.selected_product_ids:
                task.completed = True
                task.enabled = False
                task.updated_at = now_ts()
                return _store(db, task, summarize(
                    task_id=str(task.id), requested=requested, selected=0,
                    published=0, reason="所选商品均已完成或不可发布，任务已结束"),
                    moment=moment)
            if member_owner:
                empty_summary = summarize(
                    task_id=str(task.id), requested=requested, selected=0,
                    published=0, reason="这个账号没有已认领且可发布的新商品")
            else:
                from models.product import Product
                warehouse_empty = (db.query(Product.id)
                                   .filter(Product.deleted_at.is_(None))
                                   .first() is None)
                account_has = None
                if not warehouse_empty:
                    account_has = task.account_id is not None and (
                        db.query(Product.id)
                        .filter(Product.deleted_at.is_(None),
                                Product.account_id == task.account_id)
                        .first() is not None)
                empty_summary = summarize(
                    task_id=str(task.id), requested=requested, selected=0,
                    published=0, account_has_products=account_has,
                    warehouse_empty=warehouse_empty)
            return _store(db, task, empty_summary, moment=moment)
        shop_targets = targets_of(task)
        if not shop_targets:
            raise errors.validation("定时任务没有目标店铺，请重新编辑后再启用")
        items_payload = [{"warehouseId": str(item["id"])} for item in items]
        shop_count = len(shop_targets)
        merged: dict[str, Any] = {"published": 0, "submitted": 0,
                                  "failures": 0, "results": [],
                                  "publishStatuses": {}}
        shop_outcomes: list[dict[str, Any]] = []
        for target in shop_targets:
            outcome = publish_service.publish(db, {
                "confirm": True,
                "accountId": task.account_id,
                "shopId": target["shopId"],
                "template": target["template"] or task.template_name or None,
                "claimOnly": bool(task.claim_only),
                "items": items_payload,
                "batchId": batch_id,
                "scheduleId": str(task.id),
            }, operator_id=task.owner_operator_id,
                _log_operator_id=task.owner_operator_id)
            part = _publish_summary(
                outcome, task=task, requested=requested, selected=selected,
                batch_id=batch_id, with_results=with_results)
            merged["published"] += int(part.get("published") or 0)
            merged["submitted"] += int(part.get("submitted") or 0)
            merged["failures"] += int(part.get("submissionFailures") or 0)
            merged["results"].extend(part.get("results") or [])
            statuses = part.get("publishStatuses")
            if isinstance(statuses, Mapping):
                merged["publishStatuses"].update(statuses)
            shop_outcomes.append({
                "shopId": target["shopId"],
                "status": part.get("status"),
                "published": part.get("published"),
                "submitted": part.get("submitted"),
                "reason": part.get("reason") or "",
            })
        summary = summarize(
            task_id=str(task.id), requested=requested * shop_count,
            selected=selected * shop_count,
            published=merged["published"], submitted=merged["submitted"],
            failures=merged["failures"], results=merged["results"])
        if not task.claim_only:
            summary.update({
                "batchId": batch_id,
                "submissionFailures": merged["failures"],
                "publishStatuses": merged["publishStatuses"],
            })
        if shop_count > 1:
            summary["shops"] = shop_outcomes
        if task.selected_product_ids:
            summary["scheduledRunIndex"] = int(task.completed_runs or 0)
        return _store(db, task, summary, moment=moment)
    except errors.AppError as exc:
        if exc.code == errors.UPSTREAM_UNKNOWN_RESULT:
            from models.publish_log import PublishLog
            rows = db.query(PublishLog).filter(
                PublishLog.account_id == task.account_id,
                PublishLog.operator_id == task.owner_operator_id,
                PublishLog.schedule_id == str(task.id),
                PublishLog.batch_id == batch_id,
            ).all()
            if rows:
                outcome = {"published": [row.detail_id for row in rows], "records": {
                    "items": [publish_service.serialize_log(row) for row in rows]}}
                summary = _publish_summary(
                    outcome, task=task, requested=requested, selected=selected,
                    batch_id=batch_id, with_results=with_results)
                summary["reason"] = exc.message
                if task.selected_product_ids:
                    summary["scheduledRunIndex"] = int(task.completed_runs or 0)
                return _store(db, task, summary, moment=moment)
        summary = summarize(task_id=str(task.id), requested=requested,
                            selected=selected, published=0, error=exc.message)
        summary["errorType"] = type(exc).__name__
        return _store(db, task, summary, moment=moment)
    except Exception as exc:  # noqa: BLE001 - 单个任务失败不影响其他任务
        summary = summarize(task_id=str(task.id), requested=requested,
                            selected=selected, published=0, error=str(exc)[:200])
        summary["errorType"] = type(exc).__name__
        if raise_on_error:
            raise
        return _store(db, task, summary, moment=moment)
RUN_DUE_TIMEOUT_SECONDS = 1800
def refresh_processing_logs(db: Session, account_id: Any) -> int:
    try:
        from api.publish import _refresh_processing
        result = _refresh_processing(db, str(account_id) if account_id else None)
        updated = int(result.get("updated") or 0)
        if updated:
            logger.info("定时扫描前刷新回执：%d 条", updated)
        return updated
    except Exception as exc:  # noqa: BLE001 - 刷新失败不阻断扫描
        logger.warning("定时扫描前刷新回执失败：%s", exc)
        return 0
def release_stale_publish_logs(db: Session, *, max_age_seconds: int = 600) -> int:
    import time as _time
    from models.publish_log import PublishLog
    now = _time.time()
    rows = (db.query(PublishLog)
            .filter(PublishLog.status == "processing").all())
    stale = [row for row in rows
             if (now - float(row.last_requested_at or row.requested_at or 0)
                 if (row.last_requested_at or row.requested_at)
                 else max_age_seconds + 1) > max_age_seconds]
    if not stale:
        return 0
    confirmed = 0
    by_account: dict[Any, None] = {}
    for row in stale:
        by_account[row.account_id] = None
    for account_id in by_account:
        if account_id is None:
            continue
        try:
            from api.publish import _refresh_processing
            result = _refresh_processing(db, str(account_id), deep=True)
            confirmed += int(result.get("updated") or 0)
        except Exception as exc:  # noqa: BLE001 - 回源失败不阻断释放
            logger.warning("释放前深度回源失败 account=%s：%s", account_id, exc)
    if confirmed:
        db.expire_all()
        rows = (db.query(PublishLog)
                .filter(PublishLog.status == "processing").all())
        stale = [row for row in rows
                 if (now - float(row.last_requested_at or row.requested_at or 0)
                     if (row.last_requested_at or row.requested_at)
                     else max_age_seconds + 1) > max_age_seconds]
    released = 0
    for row in stale:
        from services.publish_service import _is_claim_only_log
        if _is_claim_only_log(db, row):
            row.status = "claimed"
            row.reason = "认领已完成（认领不走发布回执），自动归档"
        else:
            row.status = "unknown"
            row.reason = "超时未收到平台回执，已释放以免阻塞后续发布"
        row.finished_at = now
        released += 1
    if released:
        db.commit()
        logger.info("释放 %d 条超时未回执的发布记录（回源先确认了 %d 条）",
                    released, confirmed)
    elif confirmed:
        db.commit()
    return released
def run_due(db: Session, *, now: datetime | None = None) -> list[dict[str, Any]]:
    moment = now or datetime.now()
    try:
        account_ids = {row.account_id for row in
                       db.query(Schedule).filter(Schedule.enabled.is_(True)).all()}
        for account_id in account_ids:
            refresh_processing_logs(db, account_id)
        release_stale_publish_logs(db)
    except Exception as exc:  # noqa: BLE001 - 清理失败不阻断扫描
        logger.warning("刷新/释放发布记录失败：%s", exc)
    tasks = due_tasks(db, moment)
    if not tasks:
        return []
    grouped: dict[Any, list[Any]] = {}
    for task in tasks:
        grouped.setdefault(task.account_id, []).append(task)
    plans = [(account_id, [str(task.id) for task in group])
             for account_id, group in grouped.items()]
    if len(plans) == 1:
        account_id, task_ids = plans[0]
        return _run_plan(db, task_ids, moment)
    from concurrent.futures import ThreadPoolExecutor
    from concurrent.futures import wait as wait_futures
    summaries: list[dict[str, Any]] = []
    with _batch_guard(), ThreadPoolExecutor(max_workers=len(plans),
                            thread_name_prefix="sched") as pool:
        futures = [pool.submit(_run_plan_in_thread, task_ids, moment)
                   for _account_id, task_ids in plans]
        done, not_done = wait_futures(futures, timeout=RUN_DUE_TIMEOUT_SECONDS)
        for future in done:
            try:
                summaries.extend(future.result())
            except Exception as exc:  # noqa: BLE001 - 单账号失败不影响其他
                logger.exception("定时发布账号线程失败：%s", exc)
        for future in not_done:
            logger.error("定时发布账号线程超时（%ss），已放弃等待",
                         RUN_DUE_TIMEOUT_SECONDS)
            future.cancel()
    return summaries
def _run_plan_in_thread(task_ids: list[str],
                       moment: datetime | None = None) -> list[dict[str, Any]]:
    from db.session import session_scope
    with _batch_guard(), session_scope() as own_db:
        return _run_plan(own_db, task_ids, moment)
def _run_plan(db: Session, task_ids: list[str],
              moment: datetime | None = None) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    with _batch_guard():
        for task_id in task_ids:
            task = db.query(Schedule).filter(Schedule.id == task_id).one_or_none()
            if task is None:
                continue
            summaries.append(execute(db, task, moment=moment))
            db.commit()
    return summaries
