from __future__ import annotations
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any
from fastapi import APIRouter, Query
from api.deps import CredentialsHeader, DbSession, OperatorDep, require_permission, require_writable
from api.helpers import parse_bool
from schemas.requests import PublishRequest
from services import (
    account_service,
    audit_service,
    automation_run_service,
    operator_service,
    publish_service,
    schedule_service,
    setting_service,
)
logger = logging.getLogger(__name__)
router = APIRouter(prefix="/publish", tags=["发布"])
PUBLISH_RECORDS_PAGE_SIZE = 20
REFRESH_MAX_PAGES = 40
@router.get("/logs", summary="本机发起的发布记录")
def logs(
    db: DbSession,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    status: str | None = None,
    accountId: str | None = None,
    shopId: str | None = None,
    scheduleId: str | None = None,
    since: float | None = None,
    refresh: str | None = None,
    operator: OperatorDep = None,
) -> dict[str, Any]:
    if operator_service.role_of(operator) == operator_service.ROLE_MEMBER:
        if accountId:
            account_service.require_account(db, accountId)
        else:
            account = account_service.current_account(db)
            accountId = str(account.id) if account is not None else "0"
        operator_id = operator.id
    else:
        operator_id = None
    platform_total: Any = None
    degraded = False
    refresh_flag = parse_bool(refresh, "refresh", False)
    if refresh_flag:
        permission = ("publish_claimed" if operator_service.role_of(operator)
                      == operator_service.ROLE_MEMBER else "publish")
        operator_service.require_role(operator, permission)
    if refresh_flag:
        try:
            result = _refresh_processing(db, accountId, page_no=page,
                                         page_size=pageSize, status=status,
                                         operator_id=operator_id)
            platform_total = result.get("platformTotal")
            degraded = bool(result.get("degraded"))
        except Exception:  # noqa: BLE001 - 回源失败不该让列表报错
            logger.warning("发布记录回源失败", exc_info=True)
            degraded = True
    return publish_service.list_logs(
        db, page=page, page_size=pageSize, status=status, account_id=accountId,
        shop_id=shopId, schedule_id=scheduleId, since=since,
        platform_total=platform_total, degraded=degraded,
        operator_id=operator_id)
@router.get("/settings", summary="发布开关状态")
def publish_settings(db: DbSession) -> dict[str, Any]:
    return {
        "publishEnabled": setting_service.publish_enabled(db),
        "readOnly": setting_service.is_read_only(db),
    }
@router.post("/settings", summary="打开/关闭发布总开关",
             dependencies=[require_permission("admin")])
def set_publish_settings(payload: dict[str, Any], db: DbSession,
                         operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    enabled = payload.get("publishEnabled")
    if enabled is None:
        enabled = payload.get("enabled")
    enabled = parse_bool(enabled, "publishEnabled", False)
    setting_service.set_publish_enabled(db, enabled)
    db.commit()
    audit_service.record(db, operator=operator, action="settings.change",
                         target_kind="setting", target_id="publishEnabled",
                         detail={"name": "发布总开关", "publishEnabled": bool(enabled)})
    db.commit()
    return {"publishEnabled": setting_service.publish_enabled(db)}
@router.post("", summary="发布（单个/批量，必须 confirm=true）",
             dependencies=[require_permission("publish_claimed")])
def publish(payload: PublishRequest, db: DbSession,
            operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    body = payload.model_dump(by_alias=False, exclude_none=True)
    body["confirm"] = payload.confirm is True
    with audit_service.guard(db, operator=operator, action="publish.submit",
                             target_kind="publish",
                             target_id=str(body.get("batchId") or ""),
                             account_id=body.get("accountId"),
                             shop_id=str(body.get("shopId") or "")):
        result = publish_service.publish(db, body,
                                         operator_id=getattr(operator, "id", None))
        db.commit()
    audit_service.record(
        db, operator=operator, action="publish.submit", target_kind="publish",
        target_id=str(result.get("batchId") or ""),
        account_id=body.get("accountId"),
        shop_id=str(result.get("targetShopId") or body.get("shopId") or ""),
        message=str(result.get("warning") or ""),
        detail={"mode": result.get("mode"),
                "batchId": result.get("batchId"),
                "published": len(result.get("published") or []),
                "claimed": len(result.get("claimed") or []),
                "failures": len(result.get("failures") or []),
                "targetShopName": result.get("targetShopName"),
                "confirmedUnverifiedSpecifications": (
                    body.get("confirmUnverifiedSpecifications") is True)})
    db.commit()
    return result
def _receipt_created_at(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        return moment.replace(tzinfo=timezone(timedelta(hours=8))).timestamp()
    except (ValueError, OverflowError, OSError):
        return None
def _current_attempt_receipts(row: Any, candidates: list[Any]) -> list[Any]:
    requested_at = row.last_requested_at or row.requested_at
    if requested_at is None or not math.isfinite(requested_at):
        return []
    detail = row.detail if isinstance(row.detail, dict) else {}
    previous_receipt_id = str(detail.get("moveCollectTaskDetailId") or "")
    receipt_id = (previous_receipt_id
                  if detail.get("receiptAttemptAt") == requested_at else "")
    matches = []
    for candidate in candidates:
        created_at = _receipt_created_at(candidate.get("gmtCreate"))
        if created_at is None or created_at < math.floor(requested_at):
            continue
        if receipt_id and str(candidate.get("moveCollectTaskDetailId") or "") != receipt_id:
            continue
        if (previous_receipt_id and not receipt_id
                and str(candidate.get("moveCollectTaskDetailId") or "") == previous_receipt_id):
            continue
        matches.append(candidate)
    return matches
def _refresh_processing(db: DbSession, account_id: str | None = None, *,
                        page_no: int = 1, page_size: int = PUBLISH_RECORDS_PAGE_SIZE,
                        status: str | None = None,
                        operator_id: int | None = None,
                        max_pages: int | None = None,
                        deep: bool = False) -> dict[str, Any]:
    account, client = publish_service.account_client_for(db, account_id)
    from services.miaoshou import MiaoshouError
    updated = 0
    degraded = False
    platform_total: Any = None
    upstream_size = max(1, min(int(page_size or PUBLISH_RECORDS_PAGE_SIZE),
                               PUBLISH_RECORDS_PAGE_SIZE))
    upstream_page = max(1, int(page_no or 1))
    upstream_status = (status or None)
    if str(upstream_status or "").lower() == "processing":
        upstream_status = None
    from models.publish_log import PublishLog
    query = db.query(PublishLog).filter(
        PublishLog.account_id == account.id,
        PublishLog.status == "processing")
    pending = [row for row in query.all() if not publish_service._is_claim_only_log(db, row)]
    rows = [row for row in pending if operator_id is None or row.operator_id == operator_id]
    local_by_detail: dict[str, list[Any]] = {}
    local_by_target: dict[tuple[str, str], list[Any]] = {}
    for row in pending:
        local_by_detail.setdefault(str(row.detail_id), []).append(row)
        local_by_target.setdefault((str(row.detail_id), str(row.shop_id)), []).append(row)
    by_detail: dict[str, list[Any]] = {}
    wanted_details = {str(row.detail_id) for row in pending}
    if max_pages is not None:
        pages = max(1, int(max_pages))
    elif deep:
        pages = 1000
    else:
        pages = max(1, int(REFRESH_MAX_PAGES if wanted_details else 1))
    try:
        for offset in range(pages):
            records = client.publish_records(page_no=upstream_page + offset,
                                             page_size=upstream_size,
                                             status=upstream_status)
            data = records.get("data") or {}
            if platform_total is None:
                platform_total = data.get("total")
            chunk = data.get("moveCollectDetailList") or data.get("detailList") or []
            for item in chunk:
                if not isinstance(item, dict):
                    continue
                detail_id = item.get("detailId") or item.get("collectBoxDetailId")
                if detail_id not in (None, ""):
                    by_detail.setdefault(str(detail_id), []).append(item)
            if len(chunk) < upstream_size:
                break
            if wanted_details and wanted_details <= set(by_detail):
                break
    except (MiaoshouError, ValueError):
        degraded = True
    finally:
        client.close()
    from core.utils import now_ts
    for row in rows:
        if len(local_by_target[(str(row.detail_id), str(row.shop_id))]) != 1:
            continue
        candidates = by_detail.get(str(row.detail_id), [])
        if not candidates:
            continue
        matched = [candidate for candidate in candidates
                   if str(candidate.get("shopId") or candidate.get("targetShopId") or "")
                   == str(row.shop_id)]
        if matched:
            matched = _current_attempt_receipts(row, matched)
            found = matched[0] if len(matched) == 1 else None
        elif (len(candidates) == 1
              and len(local_by_detail[str(row.detail_id)]) == 1
              and not (candidates[0].get("shopId") or candidates[0].get("targetShopId"))):
            matched = _current_attempt_receipts(row, candidates)
            found = matched[0] if len(matched) == 1 else None
        else:
            found = None
        if found is None:
            continue
        remote_status = str(found.get("status") or "").lower()
        if remote_status in ("success", "fail", "cancel", "processing"):
            receipt_id = found.get("moveCollectTaskDetailId")
            if receipt_id not in (None, ""):
                row.detail = {**(row.detail if isinstance(row.detail, dict) else {}),
                              "moveCollectTaskDetailId": str(receipt_id),
                              "receiptAttemptAt": row.last_requested_at or row.requested_at}
            row.status = remote_status
            row.reason = str(found.get("reason") or found.get("message") or "")
            platform_item_id = found.get("platformItemId") or found.get("itemId")
            row.platform_item_id = (str(platform_item_id)
                                    if platform_item_id not in (None, "") else None)
            row.finished_at = now_ts() if remote_status != "processing" else None
            updated += 1
            if remote_status in ("success", "fail", "cancel"):
                publish_service.reconcile_product_publish(db, row)
                automation_run_service.reconcile_publish_log(db, row)
                schedule_service.reconcile_publish_log(db, row)
    db.commit()
    synced = publish_service.sync_publish_batch_statuses(db, account.id)
    if synced:
        db.commit()
    return {"updated": updated, "degraded": degraded, "accountId": str(account.id),
            "platformTotal": platform_total}
@router.post("/logs/refresh", summary="回源平台更新发布状态（best effort）",
             dependencies=[require_permission("publish_claimed")])
def refresh_logs(db: DbSession,
                 operator: OperatorDep,
                 credentials: CredentialsHeader = None,
                 accountId: str | None = None,
                 page: int = Query(default=1, ge=1),
                 pageSize: int = Query(default=PUBLISH_RECORDS_PAGE_SIZE, ge=1, le=100),
                 status: str | None = None) -> dict[str, Any]:
    require_writable(db)
    operator_id = None
    if operator_service.role_of(operator) == operator_service.ROLE_MEMBER:
        if accountId:
            account_service.require_account(db, accountId)
        else:
            account = account_service.current_account(db)
            accountId = str(account.id) if account is not None else "0"
        operator_id = operator.id
    return _refresh_processing(db, accountId, page_no=page, page_size=pageSize,
                               status=status, operator_id=operator_id)
