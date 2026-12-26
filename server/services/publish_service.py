from __future__ import annotations
import logging
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from sqlalchemy import or_
from sqlalchemy.orm import Session
from core import errors
from core.constants import (
    DETAIL_IMAGE_HARD_LIMIT,
    MAIN_IMAGE_LIMIT,
    PUBLISH_MAX_ITEMS,
    SITE_LANGUAGES,
    SITE_NAMES,
    SUPPORTED_LANGUAGES,
)
from core.locks import hold_for_session
from core.utils import (
    clean_text,
    money,
    new_batch_id,
    now_ts,
    product_key,
    redact,
)
from models.account import Account
from models.automation_run import AutomationRun, AutomationRunItem
from models.product import Product
from models.publish_log import PublishLog
from services import (
    carrier_service,
    product_service,
    setting_service,
    warehouse_service,
)
from services import (
    price_template as price_template_module,
)
from services.account_service import (
    account_client,
    cached_shops,
    map_upstream_error,
    require_shop,
)
from services.miaoshou import MiaoshouClient, MiaoshouError
logger = logging.getLogger("aohuang.publish")
PUBLISH_STATUSES = ("processing", "success", "fail", "cancel")
_DETAIL_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_TRUNCATED_IMG_TAIL = re.compile(r"<img\b[^>]*$", re.IGNORECASE)
PUBLISH_PROCESSING_SECONDS = 600.0
def _is_claim_only_log(db: Session, row: PublishLog) -> bool:
    detail = row.detail if isinstance(row.detail, dict) else {}
    if "claimOnly" in detail:
        return detail["claimOnly"] is True
    if row.batch_id:
        from models.batch import Batch
        batch = db.get(Batch, row.batch_id)
        return batch is not None and (batch.settings or {}).get("kind") == "warehouse_claim"
    return False
def _find_in_flight(db: Session, *, account: Account,
                    keys: list[str], operator_id: int | None,
                    ) -> dict[str, dict[str, Any]]:
    wanted = set(keys)
    if not wanted:
        return {}
    owner_filter = (PublishLog.operator_id.is_(None) if operator_id is None
                    else PublishLog.operator_id == operator_id)
    rows = (db.query(PublishLog)
            .filter(PublishLog.account_id == account.id,
                    owner_filter,
                    PublishLog.status == "processing")
            .all())
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row.warehouse_key or "") or product_key(row.detail_id, row.shop_id)
        if key not in wanted and row.product_id is not None:
            product = db.get(Product, row.product_id)
            if product is not None:
                key = product_key(product.detail_id, row.shop_id)
        if key not in wanted:
            continue
        if _is_claim_only_log(db, row):
            continue
        found[key] = {"detailId": row.detail_id, "shopId": row.shop_id,
                      "requestedAt": row.requested_at,
                      "lastRequestedAt": row.last_requested_at}
    return found
def _in_flight_blocker(db: Session, *, account: Account,
                       keys: list[str], operator_id: int | None) -> None:
    found = _find_in_flight(db, account=account, keys=keys,
                            operator_id=operator_id)
    if not found:
        return
    key, row = next(iter(found.items()))
    raise errors.busy(
        "这件商品的发布结果尚未确认，请先刷新发布记录核对",
        warehouseKey=key, detailId=row["detailId"], shopId=row["shopId"],
        status="processing", requestedAt=row["requestedAt"],
        lastRequestedAt=row["lastRequestedAt"])
def _already_published_blocker(db: Session, *, account: Account,
                               entries: list[dict[str, Any]],
                               target_shop_id: str,
                               operator_id: int | None) -> None:
    product_ids = {
        entry["product"].id for entry in entries
        if isinstance(entry.get("product"), Product)
    }
    raw_keys = {
        product_key(entry["detailId"], target_shop_id)
        for entry in entries if not isinstance(entry.get("product"), Product)
    }
    owner_filter = (PublishLog.operator_id.is_(None) if operator_id is None
                    else PublishLog.operator_id == operator_id)
    query = (db.query(PublishLog)
             .filter(PublishLog.account_id == account.id,
                     owner_filter,
                     PublishLog.shop_id == str(target_shop_id),
                     PublishLog.status == "success"))
    clauses = []
    if product_ids:
        clauses.append(PublishLog.product_id.in_(product_ids))
    if raw_keys:
        clauses.append(PublishLog.warehouse_key.in_(raw_keys))
    if not clauses:
        return
    rows = [row for row in query.filter(or_(*clauses)).all()
            if not _is_claim_only_log(db, row)]
    if rows:
        row = rows[0]
        raise errors.AppError(
            "ALREADY_PUBLISHED",
            "该成品已成功发布到此店铺，已阻止重复发布",
            status=409,
            details={"detailId": row.detail_id, "shopId": row.shop_id,
                     "warehouseId": str(row.product_id) if row.product_id else None},
        )
def _require_started_automation_publish(db: Session, *, entries: list[dict[str, Any]],
                                        account: Account, target_shop_id: str,
                                        operator_id: int | None = None
                                        ) -> dict[int, AutomationRunItem]:
    products = [entry["product"] for entry in entries
                if isinstance(entry.get("product"), Product)
                and entry["product"].automation_result]
    if not products:
        return {}
    if any(product.account_id != account.id for product in products):
        raise errors.AppError(
            "CONFLICT", "自动化商品必须使用创建该自动化任务的妙手账号发布", status=409)
    if any(product.draft_verified_revision != product.revision for product in products):
        raise errors.AppError(
            "CONFLICT", "自动化商品没有与当前版本匹配的妙手草稿读回核验", status=409)
    product_ids = {product.id for product in products}
    query = (db.query(AutomationRunItem, AutomationRun)
            .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
            .filter(
                AutomationRunItem.product_id.in_(product_ids),
                AutomationRunItem.process_status == "succeeded",
                AutomationRunItem.publish_status == "running",
                AutomationRun.account_id == account.id,
                AutomationRun.shop_id == str(target_shop_id),
            ))
    if operator_id is not None:
        query = query.filter(AutomationRun.owner_operator_id == operator_id)
    rows = query.all()
    eligible: dict[int, AutomationRun] = {}
    started_items: dict[int, AutomationRunItem] = {}
    for item, run in rows:
        if not isinstance(run.settings, dict) or run.settings.get("publishEnabled") is not True:
            continue
        if item.product_id in started_items:
            raise errors.AppError(
                "CONFLICT", "商品对应多个正在发布的自动化任务，请先核对任务记录", status=409)
        eligible[item.product_id] = run
        started_items[item.product_id] = item
    if product_ids - set(eligible):
        raise errors.AppError(
            "CONFLICT", "自动化商品必须由已启动的匹配自动化任务发布", status=409)
    return started_items
def serialize_log(row: PublishLog, *, account_name: str = "",
                  operator_name: str = "") -> dict[str, Any]:
    product_id = str(row.product_id) if row.product_id else None
    return {
        "logId": str(row.id),
        "detailId": row.detail_id,
        "warehouseId": product_id,
        "warehouseKey": row.warehouse_key or "",
        "shopId": row.shop_id,
        "shopName": row.shop_name or "",
        "title": row.title or "",
        "status": row.status,
        "reason": row.reason or "",
        "mode": row.mode,
        "batchId": row.batch_id or "",
        "scheduleId": row.schedule_id,
        "accountId": str(row.account_id) if row.account_id else None,
        "account": account_name,
        "operatorName": operator_name or "",
        "platformItemId": row.platform_item_id,
        "itemEditUrl": row.item_edit_url,
        "attempts": int(row.attempts or 1),
        "requestedAt": row.requested_at,
        "lastRequestedAt": row.last_requested_at or row.requested_at,
        "finishedAt": row.finished_at,
    }
def list_logs(db: Session, *, page: int = 1, page_size: int = 20,
              status: str | None = None, account_id: Any = None,
              shop_id: str | None = None, schedule_id: str | None = None,
              since: float | None = None,
              platform_total: int | None = None,
              degraded: bool = False,
              operator_id: int | None = None) -> dict[str, Any]:
    if status is not None and status != "" and status not in PUBLISH_STATUSES:
        raise errors.validation("发布状态筛选无效", field="status", value=status)
    if page < 1:
        raise errors.validation("页码必须不小于 1", field="page", value=page)
    if not 1 <= page_size <= 100:
        raise errors.validation("每页数量必须在 1 到 100 之间", field="pageSize", value=page_size)
    query = db.query(PublishLog)
    if status:
        query = query.filter(PublishLog.status == status)
    if account_id not in (None, ""):
        text = str(account_id)
        if text.isdigit():
            query = query.filter(PublishLog.account_id == int(text))
    if shop_id:
        query = query.filter(PublishLog.shop_id == str(shop_id))
    if schedule_id:
        query = query.filter(PublishLog.schedule_id == str(schedule_id))
    if since is not None:
        query = query.filter(PublishLog.requested_at >= float(since))
    if operator_id is not None:
        query = query.filter(PublishLog.operator_id == operator_id)
    total = query.count()
    rows = (query.order_by(PublishLog.requested_at.desc(), PublishLog.id.desc())
            .offset((page - 1) * page_size).limit(page_size).all())
    names = warehouse_service.account_names(db)
    operators = warehouse_service.operator_names(db)
    platform_total, total_source = _platform_total(db, account_id, upstream_total=platform_total)
    return {
        "items": [serialize_log(row, account_name=names.get(row.account_id or 0, ""),
                                operator_name=operators.get(row.operator_id or 0, ""))
                  for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
        "hasMore": page * page_size < total,
        "benchOnly": True,
        "platformTotal": platform_total,
        "totalSource": total_source,
        "degraded": degraded,
    }
def _platform_total(db: Session, account_id: Any,
                    *, upstream_total: Any = None) -> tuple[int, str]:
    value = upstream_total
    if isinstance(value, bool):
        value = None
    if value not in (None, ""):
        try:
            return max(int(value), 0), "platform"
        except (TypeError, ValueError):
            pass
    query = db.query(PublishLog)
    if account_id not in (None, ""):
        text = str(account_id)
        if text.isdigit():
            query = query.filter(PublishLog.account_id == int(text))
    return query.count(), "local"
def _upsert_log(db: Session, *, account: Account, product: Product | None,
                detail_id: str, shop_id: str, shop_name: str, title: str,
                mode: str, batch_id: str, status: str = "processing",
                schedule_id: str | None = None,
                warehouse_key: str | None = None,
                operator_id: int | None = None) -> PublishLog:
    stamp = now_ts()
    stable_key = (str(warehouse_key or "").strip()
                  or (product.warehouse_key if product is not None else ""))
    row = _find_log(db, account_id=account.id, detail_id=str(detail_id),
                    shop_id=str(shop_id), warehouse_key=stable_key,
                    operator_id=operator_id)
    if row is None:
        row = PublishLog(account_id=account.id, detail_id=str(detail_id),
                         shop_id=str(shop_id), batch_id=batch_id,
                         attempts=1, requested_at=stamp, last_requested_at=stamp)
        db.add(row)
    else:
        row.attempts = int(row.attempts or 1) + 1
        row.batch_id = batch_id
        row.last_requested_at = stamp
        row.detail_id = str(detail_id)
    row.product_id = product.id if product is not None else None
    row.warehouse_key = stable_key or product_key(detail_id, shop_id)
    row.shop_name = shop_name
    row.title = title[:512]
    row.mode = mode
    row.status = status
    row.reason = ""
    row.finished_at = None
    row.schedule_id = schedule_id
    if operator_id is not None:
        row.operator_id = operator_id
    db.flush()
    return row
def _find_log(db: Session, *, account_id: int, detail_id: str, shop_id: str,
              warehouse_key: str, operator_id: int | None) -> PublishLog | None:
    owner_filter = (PublishLog.operator_id.is_(None) if operator_id is None
                    else PublishLog.operator_id == operator_id)
    row = (db.query(PublishLog)
           .filter(PublishLog.account_id == account_id,
                   owner_filter,
                   PublishLog.detail_id == detail_id,
                   PublishLog.shop_id == shop_id)
           .order_by(PublishLog.id.desc()).first())
    if row is not None:
        return row
    key = str(warehouse_key or "").strip()
    if not key:
        return None
    return (db.query(PublishLog)
            .filter(PublishLog.account_id == account_id,
                    owner_filter,
                    PublishLog.warehouse_key == key,
                    PublishLog.shop_id == shop_id)
            .order_by(PublishLog.id.desc()).first())
def _submit_persisted_publish(db: Session, client: MiaoshouClient, *,
                              detail_ids: list[str], shop_id: str,
                              logs: list[PublishLog]) -> None:
    numeric_ids = [int(value) for value in detail_ids]
    numeric_shop_id = int(shop_id)
    if len(logs) != len(numeric_ids):
        raise errors.AppError(
            errors.UPSTREAM_UNKNOWN_RESULT,
            "发布商品与待提交记录不一致，已阻止发布", status=502)
    for row in logs:
        row.reason = "正在提交发布，等待平台回执；请勿重复发布"
    db.commit()
    try:
        client.publish_items(numeric_ids, [numeric_shop_id])
    except MiaoshouError as exc:
        rejected = (
            exc.kind == "rate_limit"
            or (exc.status is not None and 400 <= exc.status < 500 and exc.status != 408)
            or (isinstance(exc.payload, dict)
                and bool(exc.code) and exc.code not in {"0", "200", "success"})
        )
        message = redact(str(exc))[:160]
        for row in logs:
            row.status = "fail" if rejected else "processing"
            row.reason = (message if rejected else
                          f"发布结果未知，请刷新发布记录核对，勿重复提交：{message}")
            row.finished_at = now_ts() if rejected else None
        db.commit()
        if rejected:
            raise map_upstream_error(exc) from None
        raise errors.AppError(
            errors.UPSTREAM_UNKNOWN_RESULT,
            "发布请求可能已被平台受理，请刷新发布记录核对；已阻止重复发布",
            status=502, details={"detailIds": detail_ids, "shopId": shop_id},
        ) from None
def site_language(site: str) -> list[str]:
    return list(SITE_LANGUAGES.get(str(site or "").upper(), []))
def check_language(language: str | None, site: str, *,
                   allow_mismatch: bool) -> str | None:
    wanted = str(language or "").strip()
    if not wanted or allow_mismatch:
        return None
    expected = site_language(site)
    if expected:
        if wanted not in expected:
            names = "、".join(expected)
            raise errors.AppError(
                errors.SITE_LANGUAGE_MISMATCH,
                f"商品文字是 {wanted}，但目标店铺站点 {site}"
                f"（{SITE_NAMES.get(site, site)}）应使用 {names}；"
                "确认无误请传 allowMismatch: true",
                status=422,
                details={"language": wanted, "site": site, "expected": expected},
            )
        return None
    if wanted not in SUPPORTED_LANGUAGES:
        raise errors.validation(
            f"语言只能是 {' / '.join(SUPPORTED_LANGUAGES)}",
            field="language", value=wanted)
    return ("目标店铺站点未知，已跳过站点语言比对；"
            "请先重新同步店铺信息或在设置里补全站点后再发布。")
def _resolve_items(db: Session, raw: Iterable[Mapping[str, Any]]
                   ) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    missing: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise errors.validation(f"第 {index + 1} 项不是对象", field=f"items[{index}]")
        warehouse_id = item.get("warehouseId")
        detail_id = item.get("detailId")
        shop_id = item.get("shopId")
        if warehouse_id not in (None, ""):
            try:
                product = warehouse_service.resolve_product(db, warehouse_id)
            except errors.AppError as exc:
                if exc.code == errors.NOT_FOUND:
                    missing.append(str(warehouse_id))
                    continue
                raise
            resolved.append({
                "product": product,
                "detailId": product.detail_id,
                "shopId": product.shop_id,
                "warehouseId": str(product.id),
                "title": product.title or "",
                "payload": product.payload if isinstance(product.payload, dict) else {},
            })
            continue
        if detail_id in (None, "") or shop_id in (None, ""):
            raise errors.validation(
                f"第 {index + 1} 项必须给 warehouseId，或 detailId + shopId 配对",
                field=f"items[{index}]")
        text = str(detail_id).strip()
        if not text.isdigit():
            raise errors.validation(f"第 {index + 1} 项的 detailId 必须是数字",
                                    field=f"items[{index}].detailId", value=text)
        key = product_key(text, shop_id)
        product = (db.query(Product)
                   .filter(Product.warehouse_key == key, Product.deleted_at.is_(None))
                   .one_or_none())
        resolved.append({
            "product": product,
            "detailId": text,
            "shopId": str(shop_id),
            "warehouseId": str(product.id) if product else None,
            "title": product.title if product else "",
            "payload": (product.payload if product and isinstance(product.payload, dict) else {}),
        })
    if missing:
        raise errors.not_found(f"有 {len(missing)} 件商品不在仓库里：{'、'.join(missing[:5])}",
                               missing=missing)
    if not resolved:
        raise errors.validation("请至少选择一件要发布的商品", field="items")
    return resolved
def _load_carrier_payloads(db: Session, entries: list[dict[str, Any]],
                           account: Account, client: MiaoshouClient | None
                           ) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for entry in entries:
        payload = entry.get("payload") or {}
        if payload:
            payloads.append(payload)
            continue
        if client is None:
            raise errors.not_found(
                f"商品 {entry['detailId']} 不在仓库里且无法读取上游详情",
                detailId=entry["detailId"])
        try:
            response = client.shop_detail(entry["detailId"], entry["shopId"])
        except MiaoshouError as exc:
            raise map_upstream_error(exc) from None
        info = product_service.detail_block(response)["info"]
        if not info:
            raise errors.not_found(f"上游查无明细 {entry['detailId']}",
                                   detailId=entry["detailId"])
        payloads.append(info)
    return payloads
def _limit_claim_images(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from copy import deepcopy
    from services import pre_save_check
    limited: list[dict[str, Any]] = []
    for source in payloads:
        payload = deepcopy(source)
        main = payload.get("imgUrls")
        seen_images: set[str] = set()
        if isinstance(main, list):
            unique_main = []
            for image in main:
                url = str(image or "").strip()
                if not url or url in seen_images:
                    continue
                seen_images.add(url)
                unique_main.append(image)
            payload["imgUrls"] = unique_main[:MAIN_IMAGE_LIMIT]
            seen_images = {str(image or "").strip()
                           for image in payload["imgUrls"] if str(image or "").strip()}
        notes = payload.get("notes")
        if isinstance(notes, str) and notes:
            detail_seen: set[str] = set()
            kept = 0
            def rebuild_tag(match: re.Match[str]) -> str:
                nonlocal kept
                urls = pre_save_check.extract_detail_image_urls(match.group(0))
                if not urls:
                    return ""
                url = urls[0].strip()
                if url in detail_seen or kept >= DETAIL_IMAGE_HARD_LIMIT:  # noqa: B023
                    return ""
                detail_seen.add(url)  # noqa: B023
                kept += 1
                return pre_save_check.detail_images_only([url])
            payload["notes"] = _DETAIL_IMG_TAG.sub(
                rebuild_tag, _TRUNCATED_IMG_TAIL.sub("", notes))
        limited.append(payload)
    return limited
def _fill_claim_package_dimensions(
        payloads: list[dict[str, Any]], entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    adjustments: list[dict[str, Any]] = []
    dimension_fields = (
        ("packageLength", "length"),
        ("packageWidth", "width"),
        ("packageHeight", "height"),
    )
    for payload, entry in zip(payloads, entries, strict=True):
        category = product_service.category_label(payload)
        spec = warehouse_service.category_package_spec(category)
        if not spec:
            continue
        changed: dict[str, float] = {}
        for field, spec_key in dimension_fields:
            try:
                value = float(payload.get(field))
            except (TypeError, ValueError):
                value = 0
            if not math.isfinite(value) or value <= 0:
                payload[field] = float(spec[spec_key])
                changed[field] = payload[field]
        if changed:
            adjustments.append({
                "warehouseId": entry.get("warehouseId"),
                "stage": "package_dimensions",
                "source": "category_default_estimate",
                "verified": False,
                "packageDimensions": {
                    field: payload.get(field) for field, _ in dimension_fields
                },
            })
    return adjustments
def _fill_claim_size_chart(
        payloads: list[dict[str, Any]], entries: list[dict[str, Any]],
        default_url: str) -> list[dict[str, Any]]:
    default_chart = warehouse_service.normalize_size_chart_url(default_url)
    adjustments: list[dict[str, Any]] = []
    for payload, entry in zip(payloads, entries, strict=True):
        try:
            chart = warehouse_service.normalize_size_chart_url(
                payload.get("sizeChart"))
        except errors.AppError:
            chart = ""
        source = "product_payload" if chart else "workflow_setting"
        chart = chart or default_chart
        if not chart:
            continue
        if (payload.get("sizeChart") == chart
                and payload.get("sizeChartType") == "image"):
            continue
        payload["sizeChart"] = chart
        payload["sizeChartType"] = "image"
        adjustments.append({
            "warehouseId": entry.get("warehouseId"),
            "stage": "size_chart",
            "source": source,
        })
    return adjustments
def _ensure_claim_description(payload: dict[str, Any]) -> bool:
    notes = payload.get("notes")
    notes = notes if isinstance(notes, str) else ""
    if not notes:
        return False
    cleaned = notes
    cleaned = re.sub(r"<p>(?:\s|&nbsp;|<br\s*/?>)*</p>", "", cleaned)
    cleaned = re.sub(
        r"<p>((?:\s|&nbsp;)*(<img[^>]*>(?:\s|&nbsp;)*)+)</p>",
        lambda m: "".join(re.findall(r"<img[^>]*>", m.group(1))),
        cleaned,
    )
    if cleaned != notes:
        payload["notes"] = cleaned
        return True
    return False
def _dedupe_exact_duplicate_claim_colors(payload: dict[str, Any]) -> dict[str, int] | None:
    color_props = [
        prop for prop in payload.get("skuPropertyList") or []
        if isinstance(prop, dict)
        and str(prop.get("attrName") or "").casefold() in {
            "warna", "color", "colour", "颜色"}
    ]
    if len(color_props) != 1:
        return None
    prop = color_props[0]
    values = prop.get("attrValueList") or []
    groups: dict[str, list[dict[str, Any]]] = {}
    for value in values:
        if not isinstance(value, dict):
            return None
        name = str(value.get("attrValue") or "").strip()
        if not name:
            return None
        groups.setdefault(name.casefold(), []).append(value)
    duplicate_groups = [group for group in groups.values() if len(group) > 1]
    if not duplicate_groups:
        return None
    sku_map = payload.get("skuMap")
    if not isinstance(sku_map, dict):
        return None
    removed_ids: set[str] = set()
    for group in duplicate_groups:
        ids = [str(value.get("attrValueId") or "") for value in group]
        if not all(ids) or len(set(ids)) != len(ids):
            return None
        normalized_values = []
        for value in group:
            normalized = {key: item for key, item in value.items()
                          if key not in {"attrValueId", "attrValue"}}
            normalized["attrValue"] = str(value.get("attrValue") or "").strip().casefold()
            normalized_values.append(normalized)
        if any(value != normalized_values[0] for value in normalized_values[1:]):
            return None
        variants_by_id: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {}
        for value_id in ids:
            variants: dict[tuple[str, ...], dict[str, Any]] = {}
            for key, sku in sku_map.items():
                if not isinstance(sku, dict):
                    return None
                key_parts = [part for part in str(key).strip(";").split(";") if part]
                color_ids = [part for part in key_parts if part in ids]
                if not color_ids:
                    continue
                if len(color_ids) != 1:
                    return None
                if color_ids[0] != value_id:
                    continue
                dimensions = tuple(sorted(part for part in key_parts if part not in ids))
                if dimensions in variants:
                    return None
                variants[dimensions] = {name: item for name, item in sku.items()
                                        if name != "itemNum"}
            if not variants:
                return None
            variants_by_id[value_id] = variants
        baseline = variants_by_id[ids[0]]
        if any(variants != baseline for variants in variants_by_id.values()):
            return None
        removed_ids.update(ids[1:])
    removed_sku_keys = [
        key for key in sku_map
        if removed_ids.intersection(str(key).strip(";").split(";"))
    ]
    if not removed_sku_keys:
        return None
    prop["attrValueList"] = [
        value for value in values if str(value.get("attrValueId") or "") not in removed_ids
    ]
    payload["skuMap"] = {key: value for key, value in sku_map.items()
                          if key not in removed_sku_keys}
    return {"removedColorValues": len(removed_ids),
            "removedSkuVariants": len(removed_sku_keys)}
def _unique_claim_attribute_value(name: str, seen: set[str]) -> str:
    candidate = name[:50].rstrip()
    if candidate.casefold() not in seen:
        return candidate
    suffix = 2
    while True:
        marker = f" ({suffix})"
        candidate = f"{name[:50 - len(marker)].rstrip()}{marker}"
        if candidate.casefold() not in seen:
            return candidate
        suffix += 1
def _disambiguate_duplicate_claim_colors(payload: dict[str, Any]) -> int:
    renamed = 0
    for prop in payload.get("skuPropertyList") or []:
        if (not isinstance(prop, dict)
                or str(prop.get("attrName") or "").casefold() not in {
                    "warna", "color", "colour", "颜色"}):
            continue
        seen: set[str] = set()
        for value in prop.get("attrValueList") or []:
            if not isinstance(value, dict):
                continue
            name = str(value.get("attrValue") or "").strip()
            if name:
                unique = _unique_claim_attribute_value(name, seen)
                if unique != name:
                    value["attrValue"] = unique
                    renamed += 1
            seen.add(str(value.get("attrValue") or "").strip().casefold())
    return renamed
def _trim_long_claim_size_values(payload: dict[str, Any]) -> int:
    changed = 0
    for prop in payload.get("skuPropertyList") or []:
        if (not isinstance(prop, dict)
                or str(prop.get("attrName") or "").casefold() not in {
                    "saiz", "size", "规格"}):
            continue
        seen: set[str] = set()
        for value in prop.get("attrValueList") or []:
            if not isinstance(value, dict):
                continue
            name = str(value.get("attrValue") or "").strip()
            shortened = name
            if len(name) > 50:
                advice = re.search(
                    r"\s+\(?\s*(?:(?:kami\s+)?mengesyorkan|recommended|recommend|建议|推荐)\b",
                    name, re.IGNORECASE)
                if advice:
                    shortened = name[:advice.start()].rstrip()
            if shortened != name:
                unique = _unique_claim_attribute_value(shortened, seen)
                value["attrValue"] = unique
                changed += 1
            seen.add(str(value.get("attrValue") or "").strip().casefold())
    return changed
def prepare_claim_payloads(
        db: Session, payloads: list[dict[str, Any]], entries: list[dict[str, Any]],
        *, operator_id: int | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from copy import deepcopy
    if len(payloads) != len(entries):
        raise ValueError("认领商品与仓库条目数量不一致")
    source_payloads = payloads
    payloads = [deepcopy(payload) for payload in source_payloads]
    adjustments: list[dict[str, Any]] = []
    for index, payload in enumerate(payloads):
        if _ensure_claim_description(payload):
            adjustments.append({
                "warehouseId": entries[index].get("warehouseId"),
                "stage": "description",
                "source": "title",
            })
    prepared = _limit_claim_images(payloads)
    adjustments.extend(_fill_claim_package_dimensions(prepared, entries))
    configured_size_chart = warehouse_service.normalize_size_chart_url(
        warehouse_service._workflow_setting(
            db, "sizeChartUrl", "", operator_id))
    adjustments.extend(_fill_claim_size_chart(
        prepared, entries, configured_size_chart))
    from services import image_store, product_standard, product_service  # noqa: I001
    for index, item in enumerate(prepared):
        store_stats: dict[str, Any] = {}
        try:
            store_stats = image_store.persist_payload_images(item)
        except Exception as exc:  # noqa: BLE001 - 转图失败不阻断认领
            logger.warning("认领前图片转存失败 warehouseId=%s：%s",
                           entries[index].get("warehouseId"), exc)
            store_stats = {"error": str(exc)[:160]}
        if store_stats.get("stored"):
            adjustments.append({
                "warehouseId": entries[index].get("warehouseId"),
                "stage": "imageStore",
                "stored": store_stats.get("stored"),
                "failed": store_stats.get("failed"),
            })
        raw_weight = item.get("weight")
        try:
            weight_value = float(raw_weight)
        except (TypeError, ValueError):
            weight_value = None
        if weight_value is not None and weight_value > 0:
            cat_name = product_service.category_label(item)
            _dims, cap = product_standard.category_spec(cat_name)
            if weight_value > cap:
                item["weightBeforeCap"] = weight_value
                item["weight"] = cap
                adjustments.append({
                    "warehouseId": entries[index].get("warehouseId"),
                    "stage": "weight",
                    "categoryName": cat_name,
                    "weightBefore": weight_value,
                    "weightAfter": cap,
                })
    from services.pre_save_check import extract_detail_image_urls
    for index, item in enumerate(prepared):
        renamed_colors = _disambiguate_duplicate_claim_colors(item)
        trimmed_sizes = _trim_long_claim_size_values(item)
        if renamed_colors or trimmed_sizes:
            adjustments.append({
                "warehouseId": entries[index].get("warehouseId"),
                "stage": "sku",
                "renamedColorValues": renamed_colors,
                "trimmedSizeValues": trimmed_sizes,
            })
        original = entries[index].get("payload") or source_payloads[index]
        main_before = len(original.get("imgUrls") or [])
        main_after = len(item.get("imgUrls") or [])
        detail_before = len(extract_detail_image_urls(original.get("notes")))
        detail_after = len(extract_detail_image_urls(item.get("notes")))
        if main_before != main_after or detail_before != detail_after:
            adjustments.append({
                "warehouseId": entries[index].get("warehouseId"),
                "stage": "images",
                "mainImagesBefore": main_before,
                "mainImagesAfter": main_after,
                "detailImagesBefore": detail_before,
                "detailImagesAfter": detail_after,
            })
    return prepared, adjustments
def _repricing(payloads: list[dict[str, Any]], entries: list[dict[str, Any]],
               template: Mapping[str, Any] | None, rate: Any
               ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if template is None:
        return payloads, []
    from services import exchange_rate as exchange_rate_module
    currency = exchange_rate_module.currency_for_site(template.get("site"))
    priced: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    for payload, entry in zip(payloads, entries, strict=True):
        try:
            new_payload, report = price_template_module.apply_template(
                payload, template, rate=rate)
        except price_template_module.PriceTemplateError as exc:
            raise errors.AppError(errors.TEMPLATE_INVALID,
                                  f"商品 {entry['detailId']} 无法按模板重新定价：{exc}",
                                  status=422, details={"field": "template"}) from None
        samples = report.get("samples") or []
        before = samples[0].get("before") if samples else None
        after = samples[0].get("after") if samples else None
        reports.append({
            "warehouseId": entry.get("warehouseId"),
            "detailId": entry["detailId"],
            "priceBefore": money(before),
            "priceAfter": money(after),
            "currency": currency,
            "weightKg": _weight_of(new_payload),
            "changed": report.get("changedCount"),
            "skuCount": report.get("skuCount"),
        })
        priced.append(new_payload)
    return priced, reports
def _weight_of(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("weight")
    return str(value) if value not in (None, "") else None
def _template_name_for_site(db: Session, name: Any, site: str,
                            *, operator_id: int | None = None) -> Any:
    wanted_site = str(site or "").strip().upper()
    if not wanted_site:
        return name
    chosen = str(name or "").strip()
    if not chosen:
        return name
    stored = setting_service.price_templates(db, operator_id=operator_id)
    if not isinstance(stored, dict) or not stored:
        return name
    chosen_raw = stored.get(chosen)
    chosen_site = ""
    if isinstance(chosen_raw, Mapping):
        chosen_site = str(chosen_raw.get("site") or "").strip().upper()
    if chosen_site == wanted_site:
        return name
    for candidate, raw in stored.items():
        if not isinstance(raw, Mapping):
            continue
        if str(raw.get("site") or "").strip().upper() == wanted_site:
            logger.info("模板「%s」站点 %s 与目标店铺站点 %s 不一致，改用「%s」",
                        chosen or "(未选)", chosen_site or "?", wanted_site, candidate)
            return candidate
    return name
def _find_template(db: Session, name: str | None,
                   *, operator_id: int | None = None) -> Mapping[str, Any] | None:
    wanted = str(name or "").strip()
    if not wanted:
        return None
    raw = setting_service.price_templates(db, operator_id=operator_id).get(wanted)
    if not raw:
        raise errors.AppError(errors.TEMPLATE_INVALID, f"定价模板「{wanted}」不存在",
                              status=422, details={"field": "template"})
    try:
        return price_template_module.normalize_template(raw)
    except price_template_module.PriceTemplateError as exc:
        raise errors.AppError(errors.TEMPLATE_INVALID, f"定价模板不可用：{exc}",
                              status=422, details={"field": "template"}) from None
def publish(db: Session, payload: Mapping[str, Any], *,
            operator_id: int | None = None,
            _log_operator_id: int | None = None,
            _claim_progress: Callable[[dict[str, Any]], None] | None = None,
            _category_trees: dict[str, Any] | None = None,
            _reuse_carriers: dict[str, int] | None = None,
            _should_pause: Callable[[], bool] | None = None) -> dict[str, Any]:
    if payload.get("confirm") is not True:
        raise errors.AppError(errors.CONFIRM_REQUIRED,
                              "发布需要确认：请求体必须包含 \"confirm\": true",
                              status=400)
    _claim_only_request = payload.get("claimOnly") is True
    if not _claim_only_request and not setting_service.publish_enabled(db):
        raise errors.AppError(errors.PUBLISH_DISABLED,
                              "发布总开关未打开：请先在设置里开启发布",
                              status=403)
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise errors.validation("items 必须是非空数组", field="items")
    if len(items) > PUBLISH_MAX_ITEMS:
        raise errors.validation(f"一次最多发布 {PUBLISH_MAX_ITEMS} 件商品",
                                field="items", value=len(items))
    target_shop_id = clean_text(payload.get("shopId"))
    if not target_shop_id:
        raise errors.validation("请选择发布到哪个店铺", field="shopId")
    account, client = account_client_for(db, payload.get("accountId"))
    target_shop = require_shop(db, account, target_shop_id)
    from services import operator_service
    operator = operator_service.get(db, operator_id) if operator_id is not None else None
    member_publish = (operator is not None
                      and operator_service.role_of(operator) == operator_service.ROLE_MEMBER
                      )
    log_operator_id = operator_id if operator_id is not None else _log_operator_id
    operator_name = ""
    if log_operator_id is not None:
        operator_name = warehouse_service.operator_names(db).get(int(log_operator_id), "")
    entries = _resolve_items(db, items)
    automation_items = _require_started_automation_publish(
        db, entries=entries, account=account, target_shop_id=target_shop_id,
        operator_id=operator_id)
    claim_only = payload.get("claimOnly") is True
    member_automation_publish = False
    if member_publish:
        automation_ids = {entry["product"].id for entry in entries
                          if isinstance(entry.get("product"), Product)
                          and entry["product"].automation_result
                          and entry["product"].operator_id == operator.id
                          and entry["product"].account_id == account.id}
        member_automation_publish = bool(automation_ids)
        unverified_specs = []
        for entry in entries:
            product = entry.get("product")
            if not isinstance(product, Product):
                continue
            quality_status, reasons = warehouse_service._quality_review_summary(product)
            if quality_status != "verified":
                unverified_specs.append({"warehouseId": str(product.id),
                                         "reasons": reasons})
        if unverified_specs:
            logger.info("学员发布包含未核验规格商品 %s（不拦截）",
                        [item["warehouseId"] for item in unverified_specs])
    batch_id = str(payload.get("batchId") or "").strip() or new_batch_id("pub")
    language_warning: str | None = None
    publish_keys = [product_key(entry["detailId"], target_shop_id)
                    for entry in entries]
    template_name = payload.get("template")
    member_claimed_publish = member_publish and not member_automation_publish
    if member_claimed_publish and not str(template_name or "").strip():
        template_name = setting_service.selected_template_name(
            db, str(account.id), operator_id=operator_id)
    template_name = _template_name_for_site(
        db, template_name, str(target_shop.get("site") or ""), operator_id=operator_id)
    template = _find_template(db, template_name, operator_id=operator_id)
    if member_claimed_publish and template is None:
        raise errors.AppError(errors.TEMPLATE_INVALID,
                              "学员发布需要先选择可用的定价模板",
                              status=422, details={"field": "template"})
    rate = payload.get("exchangeRate")
    if rate not in (None, ""):
        try:
            rate_d = float(str(rate))
        except (TypeError, ValueError):
            raise errors.validation("汇率必须是数字", field="exchangeRate", value=rate) from None
        if not 0 < rate_d <= 1000:
            raise errors.validation("汇率必须大于 0 且不超过 1000",
                                    field="exchangeRate", value=rate)
        rate = rate_d
    titles = payload.get("titles") if isinstance(payload.get("titles"), dict) else {}
    same_shop = (not member_claimed_publish and
                 all(str(entry["shopId"]) == str(target_shop_id) for entry in entries))
    if same_shop:
        from services import collect_box_service
        try:
            alive = collect_box_service.verify_items_present(
                client,
                [str(entry["detailId"]) for entry in entries],
                str(target_shop_id))
        except Exception as exc:  # noqa: BLE001 - 查不到就当不存在，走重建
            logger.warning("校验采集箱载体失败，改走载体重建：%s", exc)
            alive = set()
        missing = {str(entry["detailId"]) for entry in entries} - set(alive)
        if missing:
            logger.info("采集箱草稿已失效 %s，改走载体重建", sorted(missing))
            same_shop = False
    mode = "direct" if same_shop else "carrier"
    warning: str | None = language_warning
    filled_sources: list[int] = []
    claim_paused = False
    published: list[str] = []
    claimed_ids: list[str] = []
    failures: list[dict[str, Any]] = []
    repriced: list[dict[str, Any]] = []
    claim_adjustments: list[dict[str, Any]] = []
    claim_price_adjustments: list[dict[str, Any]] = []
    logged: list[PublishLog] = []
    scoped_publish_keys = [f"{log_operator_id or 0}:{key}" for key in publish_keys]
    hold_for_session(
        db, scoped_publish_keys, blocking=False,
        busy_message="这件正在发布中，请等上一轮结束")
    try:
        in_flight = _find_in_flight(db, account=account, keys=publish_keys,
                                    operator_id=log_operator_id)
        if in_flight:
            blocked_products: set[str] = set()
            for entry in entries:
                key = product_key(entry["detailId"], target_shop_id)
                if key in in_flight:
                    warehouse_id = str(entry.get("warehouseId") or "")
                    if warehouse_id:
                        blocked_products.add(warehouse_id)
                    failures.append({
                        "stage": "in_flight",
                        "certain": False,
                        "warehouseId": entry.get("warehouseId"),
                        "detailId": in_flight[key]["detailId"],
                        "reason": "这件商品的发布结果尚未确认，请先在发布记录里刷新回执核对",
                    })
            kept = [entry for entry in entries
                    if str(entry.get("warehouseId") or "") not in blocked_products]
            if blocked_products:
                logger.info("发布剔除在途未确认的商品 %s（其余 %s 件继续）",
                            sorted(blocked_products), len(kept))
                entries = kept
            if not entries:
                first = next(iter(in_flight.values()))
                raise errors.busy(
                    "这一批商品的发布结果都尚未确认，请先刷新发布记录核对",
                    detailId=first["detailId"], shopId=first["shopId"],
                    status="processing", count=len(in_flight))
        if not claim_only:
            pass
        if claim_only:
            from services import collect_box_service
            collect_box_service.invalidate_account(account)
            need_rebuild = True
            if need_rebuild or (not claimed_ids and entries):
                source_payloads = _load_carrier_payloads(db, entries, account, client)
                payloads, adjustments = prepare_claim_payloads(
                    db, source_payloads, entries, operator_id=log_operator_id)
                claim_adjustments.extend(adjustments)
                from services import collect_box_service
                claim_adjustments.extend(
                    collect_box_service._reset_claim_prices_to_purchase(
                        db, account, payloads, entries,
                        target_shop_id=str(target_shop_id)))
                carrier_service.harvest_from_payloads(db, payloads)
                try:
                    listing = client.common_box_list(page_no=1, page_size=20)
                    box_rows_ = (listing.get("data") or {}).get("detailList") or []
                    if box_rows_:
                        carrier_service.harvest_from_common_box(db, box_rows_)
                        db.flush()
                except Exception as exc:  # noqa: BLE001 - 补不到就让下面报缺料
                    logger.warning("认领前补链接池失败：%s", exc)
                db.commit()
                try:
                    if _claim_progress is not None:
                        def report_claim_progress(event: dict[str, Any]) -> None:
                            enriched = dict(event)
                            source_index = enriched.get("sourceIndex")
                            if (isinstance(source_index, int)
                                    and 0 <= source_index < len(entries)):
                                enriched["warehouseId"] = entries[source_index].get(
                                    "warehouseId")
                            _claim_progress(enriched)
                        progress_options = {"progress": report_claim_progress}
                    else:
                        progress_options = {}
                    if _category_trees is not None:
                        progress_options["category_trees"] = _category_trees
                    if _reuse_carriers:
                        local_reuse: dict[int, int] = {}
                        for local_index, entry in enumerate(entries):
                            value = str(entry.get("warehouseId") or "")
                            carrier = _reuse_carriers.get(value)
                            if carrier:
                                local_reuse[local_index] = int(carrier)
                        if local_reuse:
                            progress_options["reuse_carriers"] = local_reuse
                    if _should_pause is not None:
                        progress_options["should_pause"] = _should_pause
                    filled = None
                    last_error: Exception | None = None
                    for attempt in range(3):
                        try:
                            filled = carrier_service.collect_and_fill_carriers(
                                db, client, payloads=payloads,
                                shop_id=int(target_shop_id),
                                verify_readback=not claim_only,
                                **progress_options)
                            if filled.get("saved") or filled.get("paused"):
                                break
                            last_error = carrier_service.CarrierError(
                                "载体全部写入失败")
                        except carrier_service.CarrierError as exc:
                            last_error = exc
                            if (exc.details or {}).get("permanent"):
                                raise
                        if attempt < 2:
                            logger.warning(
                                "载体重建失败（第 %d/3 次），3 秒后重试：%s",
                                attempt + 1, str(last_error)[:120])
                            time.sleep(3)
                    if filled is None:
                        raise errors.unprocessable(
                            f"认领需要新建载体并写入商品，但失败了：{last_error}") from None
                except carrier_service.CarrierError as exc:
                    details = dict(exc.details or {})
                    if details.get("permanent"):
                        raise errors.AppError(
                            errors.CARRIER_UNAVAILABLE,
                            str(exc), status=422,
                            details=details) from None
                    raise errors.unprocessable(
                        f"认领需要新建载体并写入商品，但失败了：{exc}") from None
                rebuilt = [str(v) for v in (filled.get("saved") or [])]
                claim_paused = bool(filled.get("paused"))
                claimed_ids = rebuilt
                filled_sources = filled.get("savedSources") or []
                claim_price_adjustments = [
                    {"warehouseId": entries[item["sourceIndex"]].get("warehouseId"),
                     "stage": "price",
                     "oldPrice": item.get("oldPrice"),
                     "costFloor": item.get("costFloor"),
                     "newPrice": item.get("newPrice"),
                     "skuKeys": item.get("skuKeys") or []}
                    for item in filled.get("priceAdjustments") or []
                    if isinstance(item.get("sourceIndex"), int)
                    and 0 <= item["sourceIndex"] < len(entries)
                ]
                failure_details = filled.get("failureDetails") or []
                if failure_details:
                    for item in failure_details:
                        source_index = item.get("sourceIndex")
                        entry = (entries[source_index]
                                 if isinstance(source_index, int)
                                 and 0 <= source_index < len(entries) else {})
                        failures.append({
                            "stage": "carrier",
                            "sourceIndex": source_index,
                            "warehouseId": entry.get("warehouseId"),
                            "detailId": item.get("detailId"),
                            "certain": item.get("certain") is True,
                            "reason": str(item.get("reason") or "载体写入失败")[:200],
                        })
                    rejected_carriers = [
                        int(item["detailId"])
                        for item in failure_details
                        if item.get("certain") is True
                        and str(item.get("detailId") or "").isdigit()
                    ]
                    if rejected_carriers:
                        try:
                            client.delete_collect_box(rejected_carriers)
                        except Exception as exc:  # noqa: BLE001 - retain original failures
                            logger.warning("清理明确拒绝的临时载体失败 %s: %s",
                                           rejected_carriers, exc)
                else:
                    for reason in (filled.get("failures") or []):
                        failures.append({"stage": "carrier", "certain": False,
                                         "reason": str(reason)[:200]})
                if not rebuilt and not claim_paused:
                    reason = "用本地商品数据新建载体并写入时失败"
                    if failures:
                        reason += "：" + "；".join(
                            str(item.get("reason") or "") for item in failures)[:180]
                    if any(item.get("certain") is not True for item in failures):
                        reason += "；部分结果未知，请先检查采集箱，勿重复认领"
                    raise errors.unprocessable(reason)
            from services import collect_box_service
            confirmed_ids = collect_box_service.verify_items_present(
                client, claimed_ids, str(target_shop_id))
            missing_ids = set(claimed_ids) - confirmed_ids
            if missing_ids:
                missing_sources = {str(detail_id): source_index
                                   for detail_id, source_index in zip(
                                       claimed_ids, filled_sources, strict=False)}
                failures.extend({
                    "stage": "collect_box_verify",
                    "detailId": detail_id,
                    "sourceIndex": missing_sources.get(detail_id),
                    "warehouseId": (entries[missing_sources[detail_id]].get("warehouseId")
                                    if missing_sources.get(detail_id) is not None else None),
                    "certain": False,
                    "reason": "已提交，但目标店铺采集箱列表尚未确认到该商品",
                } for detail_id in sorted(missing_ids))
                logger.warning("认领回执未出现在目标采集箱 account=%s shop=%s detailIds=%s",
                               account.id, target_shop_id, sorted(missing_ids))
            if filled_sources:
                confirmed_pairs = [
                    (str(detail_id), source_index)
                    for detail_id, source_index in zip(
                        claimed_ids, filled_sources, strict=False)
                    if str(detail_id) in confirmed_ids
                ]
                claimed_ids = [detail_id for detail_id, _ in confirmed_pairs]
                filled_sources = [source_index for _, source_index in confirmed_pairs]
            else:
                claimed_ids = [detail_id for detail_id in claimed_ids
                               if str(detail_id) in confirmed_ids]
            for entry, claimed_detail_id in _pair_entries(
                    entries, [], claimed_ids, saved_sources=filled_sources):
                product = entry.get("product")
                if product is not None and isinstance(product, Product):
                    state = dict(product.collected or {})
                    state[f"account:{account.id}"] = {
                        "at": now_ts(), "detailId": claimed_detail_id,
                        "shopId": str(target_shop_id),
                    }
                    if log_operator_id is not None:
                        state[f"operator:{log_operator_id}:account:{account.id}"] = dict(
                            state[f"account:{account.id}"])
                        warehouse_service.claim_product(db, product.id, log_operator_id)
                    product.collected = state
                    product.claimed = True
                    product.claimed_at = now_ts()
                    product.claimed_shop_id = str(target_shop_id)
                    warehouse_service.bump_revision(product)
            db.commit()
        elif same_shop:
            detail_ids = [int(entry["detailId"]) for entry in entries]
            published = [str(value) for value in detail_ids]
            if template is not None:
                template_warning = (
                    f"这 {len(entries)} 件就在目标店铺，发布的是平台里已有的草稿，"
                    f"价格已经固定；模板「{template.get('name')}」没有生效。"
                    "要改价请先在处理页按该模板重新保存这些商品。")
                warning = (f"{warning}；{template_warning}" if warning else template_warning)
        else:
            payloads = _load_carrier_payloads(db, entries, account, client)
            payloads, repriced = _repricing(payloads, entries, template, rate)
            carrier_service.harvest_from_payloads(db, payloads)
            carriers = carrier_service.collect_carriers(db, client, count=len(entries))
            site_of_payload = str((payloads[0] or {}).get("site") or "MY").upper()
            category_trees: dict[str, Any] = {}
            try:
                category_trees[site_of_payload] = client.category_tree(site_of_payload)
            except Exception as exc:  # noqa: BLE001 - 查不到就保持原类目，不阻断发布
                logger.warning("发布前查类目树失败（按原类目发布）：%s", exc)
                category_trees[site_of_payload] = False
            filled = carrier_service.fill_carriers(client, carriers, payloads,
                                                   shop_id=int(target_shop_id),
                                                   verify_readback=False,
                                                   category_trees=category_trees)
            failures.extend({"detailId": item.split(":", 1)[0], "reason": item}
                            for item in filled["failures"])
            if not filled["saved"]:
                reasons = [str(item) for item in (filled.get("failures") or [])]
                headline = reasons[0] if reasons else "载体写入失败"
                raise errors.AppError(
                    errors.CARRIER_UNAVAILABLE,
                    f"载体全部写入失败，本次没有发布任何商品。原因：{headline}",
                    status=422,
                    details={"failures": reasons[:5],
                             "failureDetails": (filled.get("failureDetails") or [])[:5],
                             "shopId": str(target_shop_id),
                             "accountId": str(account.id)})
            sources = filled.get("savedSources") or []
            filled_sources = [int(i) for i in sources if isinstance(i, int)
                              and 0 <= i < len(entries)]
            published = [str(value) for value in filled["saved"]]
            for index, detail_id in zip(sources, filled["saved"], strict=True):
                if isinstance(index, int) and 0 <= index < len(entries):
                    entry = entries[index]
                    entry["originDetailId"] = entry["detailId"]
                    entry["detailId"] = str(detail_id)
        for entry, detail_id in _pair_entries(entries, published, claimed_ids,
                                              saved_sources=filled_sources):
            title = clean_text(titles.get(entry.get("originDetailId") or entry["detailId"])
                               or titles.get(entry["detailId"])
                               or entry.get("title") or "", 512)
            row = _upsert_log(db, account=account, product=entry.get("product"),
                              detail_id=detail_id, shop_id=str(target_shop_id),
                              shop_name=str(target_shop.get("name") or ""),
                              title=title, mode=mode, batch_id=batch_id,
                              status="processing",
                              schedule_id=payload.get("scheduleId"),
                              warehouse_key=product_key(
                                  entry.get("originDetailId") or entry["detailId"],
                                  target_shop_id),
                              operator_id=log_operator_id)
            row.detail = {**(row.detail or {}), "claimOnly": claim_only}
            if claim_only and entry.get("warehouseId") not in (None, ""):
                warehouse_id = str(entry["warehouseId"])
                applied_adjustments = [
                    adjustment for adjustment in claim_adjustments
                    if str(adjustment.get("warehouseId") or "") == warehouse_id
                ]
                if applied_adjustments:
                    row.detail = {**row.detail,
                                  "claimAdjustments": applied_adjustments}
            item = automation_items.get(row.product_id)
            if item is not None and not claim_only:
                row.detail = {**row.detail, "automationRunId": item.run_id,
                              "automationRunItemId": str(item.id)}
                item.publish_result = {"batchId": batch_id,
                                       "publishLogId": str(row.id)}
                item.updated_at = now_ts()
            logged.append(row)
        db.flush()
        if published and not claim_only:
            _submit_persisted_publish(
                db, client, detail_ids=published, shop_id=str(target_shop_id), logs=logged)
        for row in logged:
            row.status = "processing"
            row.reason = "已提交，等待平台回执"
            row.finished_at = None
        db.flush()
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    try:
        _record_publish_batch(db, batch_id=batch_id, account_id=account.id,
                              shop_id=str(target_shop_id),
                              operator_id=log_operator_id, logs=logged,
                              claim_only=claim_only)
    except Exception as exc:  # noqa: BLE001 - 批次记录失败不影响发布本身
        logger.warning("发布批次记录失败 batchId=%s：%s", batch_id, exc)
    return {
        "publishRequested": True,
        "mode": mode,
        "batchId": batch_id,
        "targetShopId": str(target_shop_id),
        "targetShopName": str(target_shop.get("name") or ""),
        "published": published,
        "claimed": claimed_ids,
        "claimedWarehouseIds": [str(entry["product"].id) for entry, _ in
                                _pair_entries(entries, [], claimed_ids,
                                              saved_sources=filled_sources)
                                if isinstance(entry.get("product"), Product)],
        "failures": failures,
        "claimAdjustments": claim_adjustments + claim_price_adjustments,
        "paused": claim_paused,
        "warning": warning,
        "repriced": repriced,
        "records": {
            "total": len(logged),
            "items": [serialize_log(row, account_name=account.name,
                                    operator_name=operator_name) for row in logged],
        },
    }
def _record_publish_batch(db: Session, *, batch_id: str, account_id: int,
                          shop_id: str, operator_id: int | None,
                          logs: list, claim_only: bool) -> None:
    from models.batch import Batch
    existing = db.get(Batch, batch_id)
    if existing is not None:
        return
    results = [{
        "detailId": str(row.detail_id or ""),
        "status": str(row.status or ""),
        "message": str(row.reason or "")[:200],
        "at": row.last_requested_at,
    } for row in logs]
    status = "done" if all(r["status"] == "success" for r in results) else (
        "failed" if results and all(r["status"] in ("fail", "failed") for r in results)
        else "processing" if results and any(r["status"] == "processing" for r in results)
        else "done")
    batch = Batch(
        id=batch_id,
        status=status if results else "done",
        account_id=account_id,
        shop_id=str(shop_id or ""),
        detail_ids=[str(row.detail_id or "") for row in logs],
        current_index=len(results),
        settings={"kind": "warehouse_claim", "mode": "publish",
                  "claimOnly": claim_only},
        results=results,
        errors=[],
        finished_at=now_ts(),
        operator_id=operator_id,
    )
    db.add(batch)
    db.flush()
def sync_publish_batch_statuses(db: Session, account_id: int) -> int:
    from models.batch import Batch
    from models.publish_log import PublishLog
    processing_batches = [
        b for b in db.query(Batch).filter(
            Batch.account_id == account_id,
            Batch.status == "processing",
        ).all()
        if (b.settings or {}).get("kind") == "warehouse_claim"
        and (b.settings or {}).get("mode") == "publish"
    ]
    synced = 0
    for batch in processing_batches:
        logs = db.query(PublishLog).filter(
            PublishLog.batch_id == batch.id
        ).all()
        if not logs:
            continue
        statuses = [str(log.status or "") for log in logs]
        if any(s == "processing" for s in statuses):
            continue
        new_status = "done" if any(s == "success" for s in statuses) else "failed"
        results = [{
            "detailId": str(log.detail_id or ""),
            "status": str(log.status or ""),
            "message": str(log.reason or "")[:200],
            "at": log.last_requested_at or log.finished_at,
        } for log in logs]
        batch.status = new_status
        batch.results = results
        batch.current_index = len(results)
        batch.finished_at = now_ts()
        batch.updated_at = now_ts()
        synced += 1
    return synced
def _pair_entries(entries: list[dict[str, Any]], published: list[str],
                  claimed: list[str],
                  saved_sources: list[int] | None = None
                  ) -> list[tuple[dict[str, Any], str]]:
    ids = claimed or published
    if not ids:
        return []
    if saved_sources and len(saved_sources) == len(ids):
        paired: list[tuple[dict[str, Any], str]] = []
        for index, detail_id in zip(saved_sources, ids, strict=True):
            if isinstance(index, int) and 0 <= index < len(entries):
                paired.append((entries[index], str(detail_id)))
        return paired
    if len(ids) == len(entries):
        return list(zip(entries, ids, strict=True))
    return []
def reconcile_product_publish(db: Session, log: PublishLog) -> None:
    if log.status != "success" or log.product_id is None or _is_claim_only_log(db, log):
        return
    if log.operator_id is not None:
        from models.operator import Operator
        from services import operator_service
        operator = db.get(Operator, log.operator_id)
        if operator is None or operator_service.role_of(operator) == operator_service.ROLE_MEMBER:
            return
    product = db.get(Product, log.product_id)
    account = db.get(Account, log.account_id) if log.account_id is not None else None
    if product is None or product.deleted_at is not None or account is None:
        return
    _mark_published(db, [{"product": product, "detailId": log.detail_id}], log.shop_id, account)
def _mark_published(db: Session, entries: list[dict[str, Any]], shop_id: str,
                    account: Account) -> None:
    stamp = now_ts()
    for entry in entries:
        product = entry.get("product")
        if not isinstance(product, Product):
            continue
        draft_verified = product.draft_verified_revision == product.revision
        quality_verified = warehouse_service._quality_review_summary(product)[0] == "verified"
        product.claimed = True
        product.claimed_at = product.claimed_at or stamp
        product.claimed_shop_id = str(shop_id)
        product.status = "published"
        state = dict(product.collected or {})
        state[account.name] = {"at": stamp, "detailId": entry.get("detailId")}
        product.collected = state
        product.updated_at = stamp
        warehouse_service.bump_revision(product)
        if draft_verified:
            product.draft_verified_revision = product.revision
        if quality_verified:
            product.quality_review = {
                **(product.quality_review or {}), "verifiedRevision": product.revision,
            }
    db.flush()
def account_client_for(db: Session, account_id: Any) -> tuple[Account, MiaoshouClient]:
    from services.account_service import require_account
    account = require_account(db, account_id)
    return account, account_client(account)
def available_shops(db: Session, account: Account) -> list[dict[str, Any]]:
    from services.account_service import cached_shops, fetch_shops
    shops = cached_shops(account)
    if shops:
        return shops
    shops, _degraded = fetch_shops(db, account, refresh=True)
    return shops
