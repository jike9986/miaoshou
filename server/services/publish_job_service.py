from __future__ import annotations
import logging
from typing import Any
from sqlalchemy.orm import Session
from core import errors
from core.locks import hold_for_session
from core.utils import new_batch_id, now_ts
from db.session import SessionLocal
from models.batch import Batch, BatchItem
from models.operator import Operator
from services import account_service, batch_service, operator_service, publish_service
logger = logging.getLogger(__name__)
KIND = "publish_job"
MAX_ITEMS = 500
def _item_key(shop_id: str, warehouse_id: str) -> str:
    return f"{shop_id}:{warehouse_id}"
def _split_key(key: str) -> tuple[str, str]:
    text = str(key or "")
    shop_id, _, warehouse_id = text.partition(":")
    if not shop_id.isdigit() or not warehouse_id.isdigit():
        return "", ""
    return shop_id, warehouse_id
def _targets_of(settings: dict[str, Any],
                fallback_keys: list[str] | None = None) -> list[dict[str, str]]:
    targets: list[dict[str, str]] = []
    for raw in settings.get("targets") or []:
        if not isinstance(raw, dict):
            continue
        shop_id = str(raw.get("shopId") or "").strip()
        if not shop_id:
            continue
        targets.append({"shopId": shop_id,
                        "template": str(raw.get("template") or "").strip()})
    if targets:
        return targets
    seen: set[str] = set()
    for key in fallback_keys or []:
        shop_id, _ = _split_key(key)
        if shop_id and shop_id not in seen:
            seen.add(shop_id)
            targets.append({"shopId": shop_id, "template": ""})
    return targets
def _merge_result(rows: list[dict[str, Any]], row: dict[str, Any]) -> None:
    wanted = str(row.get("detailId") or "")
    for index, existing in enumerate(rows):
        if str(existing.get("detailId") or "") == wanted:
            rows[index] = row
            return
    rows.append(row)
def _run_plan(settings: dict[str, Any]) -> list[dict[str, Any]]:
    plan = settings.get("runPlan")
    if isinstance(plan, list) and plan:
        groups: list[dict[str, Any]] = []
        for raw in plan:
            if not isinstance(raw, dict):
                continue
            shop_id = str(raw.get("shopId") or "").strip()
            warehouse_ids = [str(value) for value in (raw.get("warehouseIds") or [])]
            if shop_id and warehouse_ids:
                groups.append({"shopId": shop_id,
                               "template": str(raw.get("template") or "").strip(),
                               "warehouseIds": warehouse_ids})
        return groups
    warehouse_ids = [str(value) for value in (settings.get("warehouseIds") or [])]
    if not warehouse_ids:
        recovered: list[str] = []
        for key in (settings.get("detailKeys") or []):
            _, warehouse_id = _split_key(str(key))
            if warehouse_id and warehouse_id not in recovered:
                recovered.append(warehouse_id)
        warehouse_ids = recovered
    return [{"shopId": str(target.get("shopId") or ""),
             "template": str(target.get("template") or "").strip(),
             "warehouseIds": list(warehouse_ids)}
            for target in _targets_of(settings, settings.get("detailKeys"))
            if str(target.get("shopId") or "").strip()]
def create(db: Session, body: dict[str, Any], account_id: int,
           operator_id: int | None) -> Batch:
    if body.get("confirm") is not True:
        raise errors.validation("请确认发布", field="confirm")
    targets = body.get("targets") or []
    if not isinstance(targets, list) or not targets:
        raise errors.validation("请选择要发布的店铺", field="targets")
    items = body.get("items") or []
    ids = [str(item.get("warehouseId") or "").strip() for item in items]
    if not ids or any(not value.isdigit() for value in ids):
        raise errors.validation("请选择仓库商品", field="items")
    if len(ids) > MAX_ITEMS or len(set(ids)) != len(ids):
        raise errors.validation(f"商品重复或数量超过 {MAX_ITEMS} 件", field="items")
    account = account_service.require_account(db, str(account_id))
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in targets:
        if not isinstance(raw, dict):
            continue
        shop_id = str(raw.get("shopId") or "").strip()
        if not shop_id.isdigit():
            raise errors.validation("目标店铺无效", field="targets")
        account_service.require_shop(db, account, shop_id)
        if shop_id in seen:
            continue
        seen.add(shop_id)
        normalized.append({"shopId": shop_id,
                           "template": str(raw.get("template") or "").strip()})
    if not normalized:
        raise errors.validation("请选择要发布的店铺", field="targets")
    operator = operator_service.get(db, operator_id) if operator_id is not None else None
    from services import group_access
    if not group_access.may_access_restricted(operator):
        from models.product import Product as _Product
        rows = (db.query(_Product.group_id)
                .filter(_Product.id.in_([int(v) for v in ids]),
                        _Product.group_id.isnot(None))
                .distinct().all())
        group_access.guard_products(db, operator, [row[0] for row in rows],
                                    action="发布")
    keys: list[str] = []
    for target in normalized:
        for warehouse_id in ids:
            keys.append(_item_key(target["shopId"], warehouse_id))
    hold_for_session(db, [f"publish-job-create:{account_id}:{operator_id}"],
                     blocking=False, busy_message="发布任务正在创建，请稍后查看批次")
    batch = Batch(
        id=new_batch_id("pub"), status="pending", account_id=account_id,
        shop_id=",".join(t["shopId"] for t in normalized)[:32],
        detail_ids=list(keys), current_index=0,
        settings={"kind": KIND,
                  "targets": normalized,
                  "warehouseIds": ids,
                  "detailKeys": keys,
                  "request": {k: v for k, v in body.items()
                              if k not in {"items", "targets", "confirm"}}},
        results=[], errors=[], operator_id=operator_id)
    db.add(batch)
    db.flush()
    db.add_all([BatchItem(batch_id=batch.id, detail_id=key, status="pending")
                for key in keys])
    db.flush()
    return batch
def get(db: Session, batch_id: str, account_id: int,
        operator: Operator | None = None) -> Batch:
    batch = batch_service.get(db, batch_id)
    if (batch.account_id != account_id
            or (batch.settings or {}).get("kind") != KIND):
        raise errors.not_found("发布任务不存在", batchId=batch_id)
    if (operator is not None
            and operator_service.role_of(operator) == operator_service.ROLE_MEMBER
            and batch.operator_id != operator.id):
        raise errors.AppError(errors.FORBIDDEN, "无权查看该任务", status=403)
    return batch
def list_jobs(db: Session, account_id: int, limit: int = 50,
              operator: Operator | None = None) -> dict[str, Any]:
    query = db.query(Batch).filter(Batch.account_id == account_id)
    if (operator is not None
            and operator_service.role_of(operator) == operator_service.ROLE_MEMBER):
        query = query.filter(Batch.operator_id == operator.id)
    rows = query.order_by(Batch.created_at.desc()).all()
    jobs = [row for row in rows if (row.settings or {}).get("kind") == KIND]
    return {"items": [batch_service.serialize(row) for row in jobs[:limit]],
            "total": len(jobs)}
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
def retry(db: Session, batch_id: str, account_id: int,
          operator: Operator | None = None) -> dict[str, Any]:
    batch = get(db, batch_id, account_id, operator)
    if batch.status in {"pending", "running"}:
        raise errors.busy("任务还在跑，等它结束再重试", batchId=batch.id)
    hold_for_session(db, [f"publish-job-retry:{account_id}:{batch.id}"],
                     blocking=False, busy_message="这个任务正在重试，请稍后刷新查看")
    settings = dict(batch.settings or {})
    items = batch_service.items_of(db, batch.id)
    if not items:
        raise errors.validation("这个任务没有明细，无法重试", field="batchId",
                                value=batch.id)
    retry_keys = {item.detail_id for item in items
                  if item.status in {"failed", "pending"}}
    if not retry_keys:
        raise errors.validation("没有需要重试的商品：所有商品都已成功",
                                field="batchId", value=batch.id)
    targets = _targets_of(settings, [item.detail_id for item in items])
    failed_by_shop: dict[str, list[str]] = {}
    for item in items:
        if item.detail_id not in retry_keys:
            continue
        shop_id, warehouse_id = _split_key(item.detail_id)
        if shop_id and warehouse_id:
            failed_by_shop.setdefault(shop_id, []).append(warehouse_id)
    plan: list[dict[str, Any]] = []
    for target in targets:
        shop_id = target["shopId"]
        warehouse_ids = failed_by_shop.get(shop_id) or []
        if warehouse_ids:
            plan.append({"shopId": shop_id,
                         "template": target["template"],
                         "warehouseIds": warehouse_ids})
    if not plan:
        raise errors.validation("没有需要重试的商品：所有商品都已成功",
                                field="batchId", value=batch.id)
    attempted = {_item_key(group["shopId"], wid)
                 for group in plan for wid in group["warehouseIds"]}
    for item in items:
        if item.detail_id in attempted:
            item.status = "pending"
            item.message = ""
            item.updated_at = now_ts()
    failed_shops = [group["shopId"] for group in plan]
    batch.status = "pending"
    batch.finished_at = None
    batch.errors = []
    batch.current_index = 0
    batch.settings = {**settings,
                      "runPlan": plan,
                      "progress": {"stage": "pending", "shopIndex": 0,
                                   "shopTotal": len(plan), "attempted": len(attempted),
                                   "succeeded": 0, "failed": 0}}
    batch.updated_at = now_ts()
    db.flush()
    return {"batch": batch_service.serialize(batch),
            "retried": len(attempted),
            "shops": failed_shops,
            "message": (f"将重试 {len(failed_shops)} 个店铺的 "
                        f"{len(attempted)} 件商品")}
def run(batch_id: str) -> None:
    db = SessionLocal()
    try:
        batch = batch_service.get(db, batch_id)
        if (batch.settings or {}).get("kind") != KIND:
            return
        started = db.query(Batch).filter(
            Batch.id == batch_id, Batch.status == "pending").update(
                {Batch.status: "running"}, synchronize_session=False)
        db.commit()
        if started != 1:
            return
        db.refresh(batch)
        settings = dict(batch.settings or {})
        plan = _run_plan(settings)
        if not plan:
            batch.status = "failed"
            batch.errors = [*(batch.errors or []), "任务没有可发布的商品，请重新创建"]
            batch.finished_at = now_ts()
            db.commit()
            return
        request = dict(settings.get("request") or {})
        attempted = {key for group in plan
                     for key in (_item_key(group["shopId"], wid)
                                 for wid in group["warehouseIds"])}
        messages: list[str] = []
        batch.settings = {**settings, "progress": {
            "stage": "publishing", "shopIndex": 0, "shopTotal": len(plan),
            "succeeded": 0, "failed": 0, "attempted": len(attempted)}}
        batch.updated_at = now_ts()
        db.commit()
        for shop_index, target in enumerate(plan, start=1):
            shop_id = str(target.get("shopId") or "")
            template = str(target.get("template") or "").strip() or None
            warehouse_ids = [str(value) for value in (target.get("warehouseIds") or [])]
            keys = [_item_key(shop_id, wid) for wid in warehouse_ids]
            for key in keys:
                item = (db.query(BatchItem)
                        .filter(BatchItem.batch_id == batch_id,
                                BatchItem.detail_id == key).first())
                if item is not None:
                    item.status = "running"
                    item.attempt += 1
            db.commit()
            body = dict(request)
            body.update({
                "items": [{"warehouseId": wid} for wid in warehouse_ids],
                "shopId": shop_id,
                "accountId": str(batch.account_id),
                "batchId": batch_id,
                "template": template,
                "claimOnly": False,
                "confirm": True,
            })
            ok_count = 0
            fail_message = ""
            price_by_warehouse: dict[str, str] = {}
            status_by_warehouse: dict[str, tuple[bool, str]] = {}
            try:
                result = publish_service.publish(
                    db, body, _log_operator_id=batch.operator_id)
                db.commit()
                ok_count = len(result.get("published") or [])
                for row in result.get("repriced") or []:
                    key = str(row.get("warehouseId") or "")
                    after = row.get("priceAfter")
                    if key and after:
                        currency = str(row.get("currency") or "").strip()
                        price_by_warehouse[key] = (
                            f"{after} {currency}".strip())
                for record in (result.get("records") or {}).get("items") or []:
                    warehouse_id = str(record.get("warehouseId") or "")
                    if not warehouse_id:
                        continue
                    state = str(record.get("status") or "")
                    if state in {"fail", "failed", "cancel", "cancelled"}:
                        status_by_warehouse[warehouse_id] = (
                            False, str(record.get("reason") or "发布失败")[:300])
                    else:
                        status_by_warehouse[warehouse_id] = (True, "")
                for failure in result.get("failures") or []:
                    warehouse_id = str(failure.get("warehouseId") or "")
                    if warehouse_id and warehouse_id not in status_by_warehouse:
                        status_by_warehouse[warehouse_id] = (
                            False, str(failure.get("reason") or "发布失败")[:300])
                failures = result.get("failures") or []
                if failures and ok_count == 0:
                    fail_message = str(failures[0].get("reason") or "发布失败")[:300]
            except Exception as exc:  # noqa: BLE001 - 单店失败不拖垮整批
                db.rollback()
                fail_message = str(exc)[:300]
                logger.warning("发布任务 %s 店铺 %s 失败", batch_id, shop_id,
                               exc_info=True)
            db.expire_all()
            batch = batch_service.get(db, batch_id)
            rows = list(batch.results or [])
            for key, warehouse_id in zip(keys, warehouse_ids, strict=False):
                item = (db.query(BatchItem)
                        .filter(BatchItem.batch_id == batch_id,
                                BatchItem.detail_id == key).first())
                if item is None:
                    continue
                known = status_by_warehouse.get(str(warehouse_id))
                if known is None:
                    succeeded = ok_count > 0
                    reason = fail_message or "发布失败"
                else:
                    succeeded, reason = known
                item.status = "ok" if succeeded else "failed"
                if succeeded:
                    price = price_by_warehouse.get(str(warehouse_id))
                    item.message = (f"已提交 · 售价 {price}" if price
                                    else "已提交，等待平台回执")
                else:
                    item.message = reason or fail_message or "发布失败"
                _merge_result(rows, {"detailId": item.detail_id,
                                     "status": item.status,
                                     "message": item.message, "shopId": shop_id,
                                     "at": now_ts()})
            shop_failed = [str(wid) for wid in warehouse_ids
                           if (status_by_warehouse.get(str(wid)) or (ok_count > 0,))[0]
                           is False]
            if shop_failed:
                messages.append(
                    f"店铺 {shop_id}：{fail_message or '部分商品发布失败'}"
                    f"（{len(shop_failed)}/{len(warehouse_ids)} 件）")
            batch.results = rows
            batch.current_index = shop_index
            batch.errors = messages
            done_rows = [r for r in rows
                         if str(r.get("detailId") or "") in attempted]
            batch.settings = {**(batch.settings or {}), "progress": {
                "stage": "publishing", "shopIndex": shop_index,
                "shopTotal": len(plan), "attempted": len(attempted),
                "succeeded": sum(1 for r in done_rows if r.get("status") == "ok"),
                "failed": sum(1 for r in done_rows if r.get("status") == "failed")}}
            batch.updated_at = now_ts()
            db.commit()
        batch = batch_service.get(db, batch_id)
        rows = list(batch.results or [])
        batch.status = "failed" if rows and all(
            r.get("status") == "failed" for r in rows) else "done"
        batch.finished_at = now_ts()
        batch.settings = {**{k: v for k, v in (batch.settings or {}).items()
                             if k != "runPlan"},
                          "progress": {
                              **(batch.settings or {}).get("progress", {}),
                              "stage": batch.status}}
        batch.updated_at = now_ts()
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("发布任务 %s 异常终止", batch_id)
        try:
            batch = batch_service.get(db, batch_id)
            if batch.status == "running":
                batch.status = "failed"
                batch.errors = [*(batch.errors or []), "任务异常终止，请到发布记录核对"]
                batch.finished_at = now_ts()
                db.commit()
        except Exception:
            db.rollback()
    finally:
        db.close()
