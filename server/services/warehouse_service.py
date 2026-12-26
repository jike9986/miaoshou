from __future__ import annotations
import logging
import hashlib
import re
import threading
import time
import zlib
from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit
from sqlalchemy import and_, false, func, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from core import errors
from core.constants import (
    DETAIL_IMAGE_HARD_LIMIT,
    MAIN_IMAGE_LIMIT,
    NEAR_LIMIT_RATIO,
    WAREHOUSE_MAX_ITEMS,
)
from core.utils import (
    money,
    now_ts,
    product_key,
)
from models.account import Account
from models.automation_run import AutomationRun, AutomationRunItem
from models.batch import Batch
from models.category import Category
from models.draft_mark import DraftMark
from models.group import Group
from models.image_job import ImageJob
from models.product import Product
from models.product_claim import ProductClaim
from models.publish_log import PublishLog
from models.setting import CUSTOM_CATEGORIES_KEY
from services import (
    category_service,
    gate_service,
    pre_save_check,
    setting_service,
    title_save_service,
    translation_coverage,
)
from services.miaoshou import MiaoshouClient, MiaoshouError
SORTS = {
    "savedDesc": (Product.saved_at.desc(), Product.id.desc()),
    "savedAsc": (Product.saved_at.asc(), Product.id.asc()),
    "priceAsc": (Product.price_min.asc(), Product.id.asc()),
    "priceDesc": (Product.price_min.desc(), Product.id.desc()),
    "titleAsc": (Product.title.asc(), Product.id.asc()),
}
STATUSES = {"ready", "claimed", "published", "archived"}
_SENSITIVE_PAYLOAD_KEY_PARTS = (
    "secret", "password", "token", "authorization", "credential", "cookie",
)
_MEMBER_PRIVATE_PAYLOAD_KEYS = {
    "accountid", "accountname", "operatorid", "owneroperatorid",
    "boundbyoperatorid",
}
logger = logging.getLogger(__name__)
AUTOMATION_LOCK_WAIT_STEP = 15
AUTOMATION_LOCK_WAIT_SECONDS = 5 * 60
def _redact_payload(value: Any, *, member_view: bool = False) -> Any:
    if isinstance(value, dict):
        safe: dict[str, Any] = {}
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if any(part in normalized for part in _SENSITIVE_PAYLOAD_KEY_PARTS):
                continue
            if normalized in {"appkey", "accesskey", "privatekey"}:
                continue
            if member_view and normalized in _MEMBER_PRIVATE_PAYLOAD_KEYS:
                continue
            safe[str(key)] = _redact_payload(item, member_view=member_view)
        return safe
    if isinstance(value, list):
        return [_redact_payload(item, member_view=member_view) for item in value]
    return value
def _category_display_name(name: str) -> str:
    from services.product_service import category_cn_display
    return category_cn_display(name)
def serialize(product: Product, *, account_name: str = "",
              include_payload: bool = False, operator_name: str = "",
              claim: ProductClaim | None = None,
              operator_id: int | None = None,
              member_view: bool = False,
              account_claim: dict[str, Any] | None = None,
              collected: dict[str, Any] | None = None,
              publish_log: PublishLog | None = None,
              published_shop_ids: list[str] | None = None,
              has_successful_publish: bool = False) -> dict[str, Any]:
    from services import product_fields
    derived = product_fields.derived_values(product.payload)
    images = derived["images"] or (
        product.images if isinstance(product.images, list) else [])
    quality_review_status, quality_review_reasons = _quality_review_summary(product)
    is_claimed = (bool(account_claim) if account_claim is not None else
                  (bool(claim) if operator_id is not None else bool(product.claimed)))
    claimed_at = (account_claim.get("at") if account_claim is not None else
                  (claim.claimed_at if claim else
                   (product.claimed_at if operator_id is None else None)))
    body: dict[str, Any] = {
        "id": str(product.id),
        "key": product.warehouse_key,
        "detailId": product.detail_id,
        "shopId": product.shop_id,
        "shopName": product.shop_name or "",
        "accountId": str(product.account_id) if product.account_id else None,
        "account": account_name,
        "title": product.title or "",
        "language": product.language or "",
        "site": product.site or "",
        "images": images,
        "image": images[0] if images else (derived["cover"] or product.cover or ""),
        "imageThumb": _thumb_url_of(images[0]) if images else "",
        "imageCount": len(images),
        "detailImageCount": len(derived["detail_images"] or []),
        "skuCount": int(product.sku_count or 0),
        "weight": _payload_weight(product),
        "purchasePriceMin": money(product.price_min),
        "purchasePriceMax": money(product.price_max),
        "purchaseCurrency": product.price_currency or "CNY",
        "cid": product.cid or "",
        "categoryId": str(product.category_id) if product.category_id else None,
        "categoryName": _category_display_name(product.category_name),
        "groupId": str(product.group_id) if product.group_id else None,
        "group": product.group_name or "",
        "savedAt": product.saved_at,
        "updatedAt": product.updated_at,
        "updatedBy": operator_name or "",
        "revision": int(product.revision or 0),
        "claimed": is_claimed,
        "claimedAt": claimed_at,
        "claimedShopId": (account_claim.get("shopId") if account_claim is not None else
                          (product.claimed_shop_id if operator_id is None else None)),
        "claimStatus": ("claimed" if account_claim else None) if account_claim is not None else (
            claim.status if claim else None),
        "legacyClaimed": bool(product.claimed),
        "collected": (collected if collected is not None else
                      (product.collected if isinstance(product.collected, dict) else {})),
        "salesLast30": int(product.sales_last_30 or 0),
        "stock": int(product.stock or 0),
        "status": (
            "published" if member_view and (has_successful_publish or
                (publish_log is not None and publish_log.status == "success")) else
            ("archived" if member_view and product.status == "archived" else
             ("claimed" if member_view and is_claimed else
              ("ready" if member_view else (product.status or "ready"))))
        ),
        "publishStatus": publish_log.status if member_view and publish_log else None,
        "publishShopId": publish_log.shop_id if member_view and publish_log else None,
        "publishedShopIds": published_shop_ids or [] if member_view else [],
        "skuProperties": product.sku_properties if isinstance(product.sku_properties, list) else [],
        "qualityReviewStatus": quality_review_status,
        "qualityReviewReasons": quality_review_reasons,
        "needsRecollect": bool(_payload_flag(product, "needsRecollect")),
        "needsRecollectReason": str(_payload_flag(product, "needsRecollectReason") or ""),
    }
    if include_payload:
        payload = product.payload if isinstance(product.payload, dict) else {}
        body["payload"] = _redact_payload(payload, member_view=member_view)
        body["qualityReview"] = product.quality_review
    if member_view:
        body["accountId"] = None
        body["account"] = ""
        body["collected"] = {}
    return body
def _payload_flag(product: Product, key: str) -> Any:
    payload = product.payload if isinstance(product.payload, dict) else {}
    return payload.get(key)
def _positive_measure(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 and number < float("inf") else None
def _payload_weight(product: Product) -> float | None:
    payload = product.payload if isinstance(product.payload, dict) else {}
    raw = payload.get("weight")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value or value <= 0 or value == float("inf"):
        return None
    return round(value, 3)
def _quality_review_summary(product: Product) -> tuple[str, list[str]]:
    review = product.quality_review
    if isinstance(review, dict) and review:
        try:
            verified_revision = int(review.get("verifiedRevision"))
        except (TypeError, ValueError):
            verified_revision = None
        if verified_revision == int(product.revision or 0):
            return "verified", []
        return "needs_review", ["stale_review"]
    payload = product.payload if isinstance(product.payload, dict) else {}
    reasons: list[str] = []
    weight = _positive_measure(payload.get("weight"))
    if weight is None:
        reasons.append("missing_weight")
    dimensions = [
        _positive_measure(payload.get(key))
        for key in ("packageLength", "packageWidth", "packageHeight")
    ]
    if any(value is None for value in dimensions):
        reasons.append("missing_dimensions")
    elif dimensions == [30, 20, 10]:
        reasons.append("default_dimensions")
    if not reasons:
        reasons.append("unverified")
    return "needs_review", reasons
CATEGORY_PACKAGE_SPECS: dict[str, dict[str, Any]] = {
    "暴走": {"length": 35, "width": 24, "height": 16, "weightRange": (0.3, 2.0)},
    "轮滑": {"length": 35, "width": 24, "height": 16, "weightRange": (0.3, 2.0)},
    "旱冰": {"length": 35, "width": 24, "height": 16, "weightRange": (0.3, 2.0)},
    "鞋": {"length": 33, "width": 22, "height": 12, "weightRange": (0.2, 1.2)},
    "服饰": {"length": 30, "width": 24, "height": 6, "weightRange": (0.1, 1.0)},
    "包": {"length": 32, "width": 24, "height": 10, "weightRange": (0.1, 1.2)},
    "配件": {"length": 20, "width": 15, "height": 8, "weightRange": (0.05, 1.0)},
}
DEFAULT_PACKAGE_SPEC = {"length": 30, "width": 20, "height": 10, "weightRange": (0.05, 1.2)}
CATEGORY_DEFAULT_WEIGHT: dict[str, float] = {
    "暴走": 0.8,
    "轮滑": 0.8,
    "旱冰": 0.8,
    "鞋": 0.6,
    "服饰": 0.3,
    "包": 0.4,
    "配件": 0.2,
}
DEFAULT_WEIGHT_KG = 0.6
def category_default_weight(category_name: Any) -> float:
    name = str(category_name or "").strip()
    for keyword, weight in CATEGORY_DEFAULT_WEIGHT.items():
        if keyword in name:
            return weight
    for keyword in ("裤", "衣", "裙", "袜", "帽"):
        if keyword in name:
            return CATEGORY_DEFAULT_WEIGHT["服饰"]
    return DEFAULT_WEIGHT_KG
def category_min_weight(category_name) -> float:
    name = str(category_name or "").strip().casefold()
    for keyword, weight in CATEGORY_MIN_WEIGHT.items():
        if keyword.casefold() in name:
            return weight
    return WEIGHT_AUTO_MIN
def _weight_hard_max_for(category_name: Any = "", override: Any = None) -> float:
    if override not in (None, ""):
        try:
            value = float(override)
            if WEIGHT_LIMIT_RANGE[0] <= value <= WEIGHT_LIMIT_RANGE[1]:
                return value
        except (TypeError, ValueError):
            pass
    spec = category_package_spec(category_name)
    if spec:
        return max(WEIGHT_HARD_MAX, float(spec["weightRange"][1]))
    return WEIGHT_HARD_MAX
def category_package_spec(category_name: Any) -> dict[str, Any] | None:
    name = str(category_name or "").strip()
    if not name:
        return dict(DEFAULT_PACKAGE_SPEC)
    for keyword, spec in CATEGORY_PACKAGE_SPECS.items():
        if keyword in name:
            return dict(spec)
    for keyword in ("裤", "衣", "裙", "袜", "帽"):
        if keyword in name:
            return dict(CATEGORY_PACKAGE_SPECS["服饰"])
    return dict(DEFAULT_PACKAGE_SPEC)
def account_names(db: Session) -> dict[int, str]:
    return {row.id: row.name for row in db.query(Account).all()}
def operator_names(db: Session) -> dict[int, str]:
    from models.operator import Operator
    return {row.id: (row.name or "") for row in db.query(Operator).all()}
def _is_member(db: Session, operator_id: int | None) -> bool:
    if operator_id is None:
        return False
    from services import operator_service
    return operator_service.role_of(operator_service.get(db, operator_id)) == (
        operator_service.ROLE_MEMBER)
def _assert_member_account_access(db: Session, account_id: int | None,
                                  operator_id: int | None) -> None:
    if not _is_member(db, operator_id):
        return
    from services import account_service
    if not account_service.has_account_access(db, account_id, operator_id):
        raise errors.AppError(errors.FORBIDDEN,
                              "无权访问其他学员的仓库商品", status=403)
def _owned_account_ids(db: Session, operator_id: int):
    from services import account_service
    return account_service.visible_account_ids_for_member(db, operator_id)
def _source_owned_product_ids(db: Session, operator_id: int):
    from services import account_service
    account_ids = account_service.visible_account_ids_for_member(db, operator_id)
    return (db.query(AutomationRunItem.product_id)
            .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
            .filter(AutomationRun.owner_operator_id == operator_id,
                    AutomationRun.account_id.in_(account_ids),
                    AutomationRunItem.product_id.is_not(None)))
def _assert_member_product_access(db: Session, product: Product,
                                  operator_id: int | None) -> None:
    if not _is_member(db, operator_id) or not product.automation_result:
        return
    from services import account_service
    if (product.account_id is None
            or not account_service.has_account_access(
                db, product.account_id, int(operator_id))):
        raise errors.AppError(errors.FORBIDDEN,
                              "无权访问其他学员的自动化处理结果", status=403)
    source_run = (db.query(AutomationRunItem.id)
                  .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
                  .filter(AutomationRunItem.product_id == product.id,
                          AutomationRun.owner_operator_id == operator_id)
                  .first())
    if source_run is None:
        raise errors.AppError(errors.FORBIDDEN,
                              "无权访问其他学员的自动化处理结果", status=403)
def _apply_visible_groups(db: Session, query, viewer=None, *,
                          operator_id: int | None = None):
    from services import group_access, operator_service
    op = viewer
    if op is None and operator_id not in (None, ""):
        try:
            op = operator_service.get(db, operator_id)
        except Exception:  # noqa: BLE001 - id 非法或操作员已删除
            op = None
    restricted = group_access.visible_group_ids(db, op)
    if not restricted:
        return query
    return query.filter(or_(Product.group_id.is_(None),
                            Product.group_id.notin_(restricted)))
def _scope_member_products(db: Session, query, operator_id: int | None):
    if _is_member(db, operator_id):
        query = query.filter(or_(
            Product.automation_result.is_(False),
            Product.id.in_(_source_owned_product_ids(db, int(operator_id))),
        ))
    return query
def _claim_account_keys(db: Session, operator_id: int | None,
                        claim_account_id: Any = None) -> list[str] | None:
    member_view = _is_member(db, operator_id)
    if claim_account_id not in (None, ""):
        text = str(claim_account_id)
        if not text.isdigit():
            raise errors.validation("claimAccountId 须为数字", field="claimAccountId")
        account = db.get(Account, int(text))
        if account is None:
            raise errors.not_found("妙手账号不存在", accountId=text)
        _assert_member_account_access(db, account.id, operator_id)
        if member_view:
            return [f"operator:{operator_id}:account:{account.id}"]
        keys = [f"account:{account.id}"]
        if (account.name and
                db.query(Account.id).filter(Account.name == account.name).count() == 1):
            keys.append(account.name)
        return keys
    if member_view:
        owned_ids = _owned_account_ids(db, int(operator_id))
        if not owned_ids:
            return None
        return [f"operator:{operator_id}:account:{ident}" for ident in owned_ids]
    return None
def reconcile_member_claims(db: Session, *, operator_id: int,
                            account_id: Any) -> dict[str, int]:
    from services import account_service, collect_box_service
    text = str(account_id or "")
    if not text.isdigit():
        raise errors.validation("accountId 须为数字", field="accountId")
    account = db.get(Account, int(text))
    if account is None:
        raise errors.not_found("妙手账号不存在", accountId=text)
    if not account_service.has_account_access(db, account.id, operator_id):
        raise errors.AppError(errors.FORBIDDEN, "无权访问该妙手账号", status=403)
    claim_key = f"operator:{operator_id}:account:{account.id}"
    products = _scope_member_products(
        db, active_query(db).filter(Product.automation_result.is_(False)), operator_id
    ).all()
    candidates: dict[tuple[str, str], list[Product]] = {}
    for product in products:
        collected = product.collected if isinstance(product.collected, dict) else {}
        marker = collected.get(claim_key)
        if not isinstance(marker, dict):
            continue
        detail_id = str(marker.get("detailId") or "")
        shop_id = str(marker.get("shopId") or "")
        if detail_id.isdigit() and shop_id.isdigit():
            candidates.setdefault((shop_id, detail_id), []).append(product)
    present: set[tuple[str, str]] = set()
    if candidates:
        from services.miaoshou import MiaoshouError
        client = account_service.account_client(account)
        try:
            for shop_id in {shop for shop, _ in candidates}:
                detail_ids = {detail for shop, detail in candidates if shop == shop_id}
                found = collect_box_service.verify_items_present(client, detail_ids, shop_id)
                present.update((shop_id, detail_id) for detail_id in found)
        except MiaoshouError as exc:
            raise account_service.map_upstream_error(exc) from None
        finally:
            client.close()
    cleared = 0
    for (shop_id, detail_id), rows in candidates.items():
        is_present = (shop_id, detail_id) in present
        for product in rows:
            collected = dict(product.collected or {})
            marker = collected.get(claim_key)
            if not isinstance(marker, dict):
                continue
            if is_present:
                claim_product(db, product.id, operator_id)
                continue
            collected.pop(claim_key, None)
            account_key = f"account:{account.id}"
            account_marker = collected.get(account_key)
            account_detail_id = str(account_marker.get("detailId") or "") if isinstance(
                account_marker, dict) else ""
            account_shop_id = str(account_marker.get("shopId") or "") if isinstance(
                account_marker, dict) else ""
            if account_detail_id == detail_id and account_shop_id == shop_id:
                collected.pop(account_key, None)
            product.collected = collected
            claim = db.query(ProductClaim).filter(
                ProductClaim.product_id == product.id,
                ProductClaim.owner_operator_id == operator_id,
            ).one_or_none()
            if claim is not None:
                claim.status = "released"
            bump_revision(product)
            cleared += 1
    return {"checked": sum(len(rows) for rows in candidates.values()),
            "present": sum(len(rows) for key, rows in candidates.items() if key in present),
            "cleared": cleared}
def _claim_expression(keys: list[str] | None):
    if keys is None:
        return None
    return or_(*(and_(Product.collected[key]["detailId"].as_string().is_not(None),
                      Product.collected[key]["detailId"].as_string() != "")
                 for key in keys)) if keys else false()
def _legacy_member_claim_expression(db: Session, operator_id: int):
    return db.query(ProductClaim.id).filter(
        ProductClaim.product_id == Product.id,
        ProductClaim.owner_operator_id == operator_id,
        Product.account_id.is_(None),
    ).exists()
def _claim_record(product: Product, keys: list[str] | None) -> dict[str, Any] | None:
    if keys is None:
        return None
    collected = product.collected if isinstance(product.collected, dict) else {}
    return next((value for key in keys if isinstance(value := collected.get(key), dict)
                 and value.get("detailId") not in (None, "")), {})
def _visible_collected(product: Product, keys: list[str] | None) -> dict[str, Any]:
    collected = product.collected if isinstance(product.collected, dict) else {}
    if keys is None:
        return collected
    return {key: collected[key] for key in keys if key in collected}
def _formal_publish_query(db: Session):
    marker = PublishLog.detail["claimOnly"].as_boolean()
    legacy_claim = db.query(Batch.id).filter(
        Batch.id == PublishLog.batch_id,
        Batch.settings["kind"].as_string() == "warehouse_claim",
    ).exists()
    return db.query(PublishLog).filter(~or_(
        marker.is_(True), and_(marker.is_(None), legacy_claim)))
def _latest_operator_publish_logs(db: Session, operator_id: int | None,
                                  product_ids: list[int],
                                  account_ids: list[int] | None = None
                                  ) -> dict[int, PublishLog]:
    if operator_id is None or not product_ids:
        return {}
    owned_accounts = (_owned_account_ids(db, operator_id)
                      if account_ids is None else account_ids)
    rows = (_formal_publish_query(db)
            .filter(PublishLog.operator_id == operator_id,
                    PublishLog.account_id.in_(owned_accounts),
                    PublishLog.product_id.in_(product_ids))
            .order_by(PublishLog.requested_at.desc(), PublishLog.id.desc()).all())
    latest: dict[int, PublishLog] = {}
    for row in rows:
        if row.product_id is not None:
            latest.setdefault(row.product_id, row)
    return latest
def _successful_operator_publish_shops(
    db: Session, operator_id: int | None, product_ids: list[int],
    account_ids: list[int] | None = None,
) -> dict[int, list[str]]:
    if operator_id is None or not product_ids:
        return {}
    owned_accounts = (_owned_account_ids(db, operator_id)
                      if account_ids is None else account_ids)
    rows = (_formal_publish_query(db).with_entities(PublishLog.product_id, PublishLog.shop_id)
            .filter(PublishLog.operator_id == operator_id,
                    PublishLog.account_id.in_(owned_accounts),
                    PublishLog.product_id.in_(product_ids),
                    PublishLog.status == "success").all())
    shops: dict[int, set[str]] = {}
    for product_id, shop_id in rows:
        if product_id is not None:
            published_shops = shops.setdefault(product_id, set())
            if shop_id:
                published_shops.add(str(shop_id))
    return {product_id: sorted(shop_ids) for product_id, shop_ids in shops.items()}
def active_query(db: Session):
    return db.query(Product).filter(Product.deleted_at.is_(None))
def resolve_product(db: Session, ident: Any, *, account_id: int | None = None) -> Product:
    text = str(ident or "").strip()
    if not text:
        raise errors.validation("商品标识不能为空", field="id")
    query = active_query(db)
    if text.isdigit():
        product = query.filter(Product.id == int(text)).one_or_none()
    else:
        key_query = query.filter(Product.warehouse_key == text)
        if account_id is not None:
            product = key_query.filter(Product.account_id == account_id).one_or_none()
        else:
            matches = key_query.limit(2).all()
            if len(matches) > 1:
                raise errors.AppError(
                    errors.AMBIGUOUS_PRODUCT,
                    "商品键在多个妙手账号下重复，请使用仓库商品 ID",
                    status=409,
                    details={"warehouseKey": text, "hint": "useWarehouseId"},
                )
            product = matches[0] if matches else None
    if product is None:
        raise errors.not_found(f"仓库里没有商品 {text}", id=text)
    return product
def list_products(db: Session, *, page: int = 1, page_size: int = 24,
                  category_id: Any = None, cid: Any = None, group_id: Any = None,
                  group: str | None = None, q: str | None = None,
                  account_id: Any = None, status: str | None = None,
                  quality_status: str | None = None,
                  source_status: str | None = None,
                  claimed: bool | None = None, sort: str = "savedDesc",
                  operator_id: int | None = None,
                  claim_account_id: Any = None,
                  operator: Any = None,
                  ) -> dict[str, Any]:
    if page < 1:
        raise errors.validation("页码必须不小于 1", field="page", value=page)
    if not 1 <= page_size <= 1000:
        raise errors.validation("每页数量必须在 1 到 1000 之间", field="pageSize", value=page_size)
    if sort not in SORTS:
        raise errors.validation("排序方式无效", field="sort", value=sort)
    if status is not None and status not in STATUSES:
        raise errors.validation("状态筛选无效", field="status", value=status)
    if quality_status not in (None, "verified", "needs_review"):
        raise errors.validation("规格核验状态无效", field="qualityStatus", value=quality_status)
    if source_status not in (None, "missing", "present"):
        raise errors.validation("货源状态无效", field="sourceStatus", value=source_status)
    if q is not None and len(str(q)) > 64:
        raise errors.validation("搜索词不能超过 64 个字符", field="q")
    query = active_query(db).filter(Product.automation_result.is_(False))
    reviewed_revision = Product.quality_review["verifiedRevision"].as_integer()
    if quality_status == "verified":
        query = query.filter(Product.quality_review.is_not(None),
                             reviewed_revision == Product.revision)
    if source_status:
        if db.bind.dialect.name == "postgresql":
            _url = func.coalesce(
                Product.payload.op("->>")("sourceUrl"),
                Product.payload.op("->>")("sourceItemId"),
            )
        else:
            _url = func.coalesce(
                func.json_extract(Product.payload, "$.sourceUrl"),
                func.json_extract(Product.payload, "$.sourceItemId"),
            )
        has_source = and_(_url.is_not(None), _url != "")
        query = query.filter(has_source if source_status == "present"
                             else ~has_source)
    elif quality_status == "needs_review":
        query = query.filter(or_(Product.quality_review.is_(None),
                                 reviewed_revision.is_(None),
                                 reviewed_revision != Product.revision))
    member_view = _is_member(db, operator_id)
    viewer = operator
    if viewer is None and operator_id not in (None, ""):
        from models.operator import Operator as _Operator
        viewer = db.get(_Operator, int(operator_id))
    account_claim_keys = _claim_account_keys(db, operator_id, claim_account_id)
    account_claim_expr = _claim_expression(account_claim_keys)
    owned_accounts = (([int(claim_account_id)] if claim_account_id not in (None, "") else
                       _owned_account_ids(db, int(operator_id))) if member_view else [])
    if member_view and account_id not in (None, ""):
        text = str(account_id)
        if not text.isdigit():
            raise errors.validation("accountId 须为数字", field="accountId")
    query = _scope_member_products(db, query, operator_id)
    query = _apply_visible_groups(db, query, viewer)
    if category_id not in (None, ""):
        cid_value = str(category_id)
        if cid_value.isdigit():
            query = query.filter(or_(Product.category_id == int(cid_value),
                                     Product.cid == cid_value))
        else:
            query = query.filter(Product.cid == cid_value)
    if cid not in (None, ""):
        query = query.filter(Product.cid == str(cid))
    if group_id not in (None, ""):
        text = str(group_id)
        if text.isdigit():
            query = query.filter(Product.group_id == int(text))
        else:
            query = query.filter(Product.group_name == text)
    if group:
        query = query.filter(Product.group_name == str(group))
    if status:
        if member_view and status == "published":
            own_success = _formal_publish_query(db).filter(
                PublishLog.product_id == Product.id,
                PublishLog.operator_id == operator_id,
                PublishLog.account_id.in_(owned_accounts),
                PublishLog.status == "success",
            ).exists()
            query = query.filter(own_success)
        elif not member_view and account_claim_expr is not None and status == "claimed":
            query = query.filter(account_claim_expr)
        elif not member_view and account_claim_expr is not None and status == "ready":
            query = query.filter(~account_claim_expr, Product.status != "archived")
        elif member_view and status == "claimed":
            own_success = _formal_publish_query(db).filter(
                PublishLog.product_id == Product.id,
                PublishLog.operator_id == operator_id,
                PublishLog.account_id.in_(owned_accounts),
                PublishLog.status == "success",
            ).exists()
            query = query.filter(account_claim_expr, ~own_success)
        elif member_view and status == "ready":
            own_success = _formal_publish_query(db).filter(
                PublishLog.product_id == Product.id,
                PublishLog.operator_id == operator_id,
                PublishLog.account_id.in_(owned_accounts),
                PublishLog.status == "success",
            ).exists()
            query = query.filter(~own_success, ~account_claim_expr,
                                 Product.status != "archived")
        else:
            query = query.filter(Product.status == status)
    if claimed is not None:
        if account_claim_expr is not None:
            query = query.filter(account_claim_expr if claimed else ~account_claim_expr)
        elif operator_id is None:
            query = query.filter(Product.claimed.is_(bool(claimed)))
        else:
            owned_claim = (_legacy_member_claim_expression(db, operator_id)
                           if member_view else db.query(ProductClaim.id).filter(
                               ProductClaim.product_id == Product.id,
                               ProductClaim.owner_operator_id == operator_id,
                           ).exists())
            query = query.filter(owned_claim if claimed else ~owned_claim)
    needle = str(q or "").strip()
    if needle:
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        query = query.filter(or_(Product.title.ilike(pattern, escape="\\"),
                                 Product.detail_id.like(pattern, escape="\\"),
                                 Product.category_name.ilike(pattern, escape="\\")))
    total = query.count()
    rows = (query.order_by(*SORTS[sort])
            .offset((page - 1) * page_size).limit(page_size).all())
    names = account_names(db)
    operators = operator_names(db)
    claims = {}
    if operator_id is not None and rows:
        claim_query = db.query(ProductClaim).filter(
            ProductClaim.owner_operator_id == operator_id,
            ProductClaim.product_id.in_([item.id for item in rows]),
        )
        if member_view and account_claim_keys is None:
            legacy_product_ids = [item.id for item in rows if item.account_id is None]
            claim_query = claim_query.filter(
                ProductClaim.product_id.in_(legacy_product_ids or [-1]))
        claims = {row.product_id: row for row in claim_query.all()}
    publish_logs = (_latest_operator_publish_logs(
        db, operator_id, [item.id for item in rows], owned_accounts) if member_view else {})
    successful_publish_shops = (_successful_operator_publish_shops(
        db, operator_id, [item.id for item in rows], owned_accounts) if member_view else {})
    items = [serialize(row, account_name=names.get(row.account_id or 0, ""),
                       operator_name=operators.get(row.operator_id or 0, ""),
                       claim=claims.get(row.id), operator_id=operator_id,
                       member_view=member_view, publish_log=publish_logs.get(row.id),
                       account_claim=_claim_record(row, account_claim_keys),
                       collected=_visible_collected(row, account_claim_keys),
                       published_shop_ids=successful_publish_shops.get(row.id, []),
                       has_successful_publish=row.id in successful_publish_shops)
             for row in rows]
    stats_account_id: int | None = None
    if account_id not in (None, ""):
        try:
            stats_account_id = int(str(account_id))
        except (TypeError, ValueError):
            stats_account_id = None
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
        "hasMore": page * page_size < total,
        "facets": facets(db, operator_id=operator_id),
        "stats": stats(db, account_id=stats_account_id, operator_id=operator_id,
                       account_claim_expr=account_claim_expr,
                       claim_account_id=claim_account_id),
    }
def _label_key(label: str) -> int:
    return -abs(zlib.crc32(str(label or "").encode("utf-8"))) % 100000
def _merge_same_name(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order: list[str] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        name = str(entry.get("name") or "").strip()
        if name not in grouped:
            grouped[name] = []
            order.append(name)
        grouped[name].append(entry)
    merged: list[dict[str, Any]] = []
    for name in order:
        items = grouped[name]
        if len(items) == 1:
            merged.append(dict(items[0], name=name))
            continue
        tagged = [item for item in items if not item.get("cid")]
        if not tagged:
            merged.extend(dict(item, name=name) for item in items)
            continue
        head = dict(items[0])
        head["name"] = name
        head["count"] = sum(int(item.get("count") or 0) for item in items)
        for item in items:
            if item.get("cid"):
                head["cid"] = item["cid"]
                head["categoryId"] = item.get("categoryId")
                break
        merged.append(head)
    return merged
CUSTOM_CATEGORY_MAX = 200
CUSTOM_CATEGORY_NAME_MAX = 30
def custom_categories(db: Session) -> list[dict[str, Any]]:
    raw = setting_service.get(db, CUSTOM_CATEGORIES_KEY, None)
    if not isinstance(raw, list):
        return []
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if name and name not in names:
            names.append(name)
    return [{"name": name, "cid": "", "count": 0} for name in names]
def _save_custom_categories(db: Session, names: list[str]) -> list[dict[str, Any]]:
    setting_service.put(db, CUSTOM_CATEGORIES_KEY, list(names))
    return custom_categories(db)
def add_custom_category(db: Session, name: Any) -> list[dict[str, Any]]:
    text = str(name or "").strip()[:CUSTOM_CATEGORY_NAME_MAX]
    if not text:
        raise errors.validation("分类名不能为空", field="name")
    names = [item["name"] for item in custom_categories(db)]
    if text in names:
        return custom_categories(db)
    if len(names) >= CUSTOM_CATEGORY_MAX:
        raise errors.validation(f"自定义分类最多 {CUSTOM_CATEGORY_MAX} 个",
                                field="name", value=len(names))
    names.append(text)
    return _save_custom_categories(db, names)
def remove_custom_category(db: Session, name: Any) -> list[dict[str, Any]]:
    text = str(name or "").strip()
    names = [item["name"] for item in custom_categories(db)]
    target = text[:CUSTOM_CATEGORY_NAME_MAX]
    remaining = [item for item in names if item != text and item != target]
    if len(remaining) == len(names):
        return custom_categories(db)
    return _save_custom_categories(db, remaining)
def rename_custom_category(db: Session, old: Any, new: Any) -> list[dict[str, Any]]:
    old_text = str(old or "").strip()
    old_key = old_text[:CUSTOM_CATEGORY_NAME_MAX]
    new_text = str(new or "").strip()[:CUSTOM_CATEGORY_NAME_MAX]
    if not new_text:
        raise errors.validation("分类名不能为空", field="name")
    names = [item["name"] for item in custom_categories(db)]
    if old_key not in names:
        raise errors.not_found(f"自定义分类「{old_text}」不存在", name=old_text)
    if old_key == new_text:
        return custom_categories(db)
    updated: list[str] = []
    for name in names:
        if name == old_key:
            if new_text not in updated:
                updated.append(new_text)
            continue
        if name not in updated:
            updated.append(name)
    return _save_custom_categories(db, updated)
def facets(db: Session, *, operator_id: int | None = None) -> dict[str, Any]:
    visible = _scope_member_products(
        db, active_query(db).filter(Product.automation_result.is_(False)), operator_id)
    rows = (visible
            .with_entities(Product.group_id, Product.group_name, Product.cid,
                           Product.category_id, Product.category_name)
            .all())
    overall = len(rows)
    custom = custom_categories(db)
    custom_names = {item["name"] for item in custom}
    groups = {row.id: row for row in db.query(Group).all()}
    category_counts: dict[str, dict[str, Any]] = {}
    group_counts: dict[int, int] = {}
    uncategorized = 0
    for group_id, group_name, cid, category_id, category_name in rows:
        label = (group_name or (groups.get(group_id).name if group_id in groups else "")).strip()
        if group_id or label:
            key = int(group_id) if group_id else _label_key(label)
            group_counts[key] = group_counts.get(key, 0) + 1
            continue
        if not cid and not category_name and not category_id:
            uncategorized += 1
            continue
        plain = str(category_name or "").strip()
        if plain and plain in custom_names:
            bucket = category_counts.setdefault(f"custom:{plain}", {
                "name": plain,
                "cid": "",
                "categoryId": None,
                "count": 0,
            })
            bucket["count"] += 1
            continue
        bucket_key = str(cid or category_id or category_name)
        bucket = category_counts.setdefault(bucket_key, {
            "name": category_name or (f"类目 {cid}" if cid else "未分类"),
            "cid": cid or "",
            "categoryId": str(category_id) if category_id else None,
            "count": 0,
        })
        bucket["count"] += 1
    for item in custom:
        category_counts.setdefault(f"custom:{item['name']}", {
            "name": item["name"],
            "cid": "",
            "categoryId": None,
            "count": 0,
        })
    category_list = _merge_same_name(list(category_counts.values()))
    category_list.sort(key=lambda item: (-item["count"], item["name"]))
    if uncategorized:
        category_list.append({"name": "未分类", "cid": "", "categoryId": None,
                              "count": uncategorized})
    group_list: list[dict[str, Any]] = []
    from services import group_access, operator_service
    viewer = (operator_service.get(db, operator_id)
              if operator_id is not None else None)
    hidden_groups = group_access.visible_group_ids(db, viewer) or set()
    for row in sorted(groups.values(), key=lambda item: (item.sort, item.name)):
        if int(row.id) in hidden_groups:
            continue
        group_list.append({
            "id": str(row.id),
            "name": row.name,
            "color": row.color or "slate",
            "count": group_counts.get(row.id, 0),
        })
    known = {row.name for row in groups.values()}
    for (_group_id, group_name, _cid, _cat_id, _cat_name) in rows:
        name = str(group_name or "").strip()
        if name and name not in known:
            known.add(name)
            group_list.append({"id": None, "name": name, "color": "slate",
                               "count": group_counts.get(_label_key(name), 0)})
    account_counts: dict[int | None, int] = {}
    for (acc_id,) in visible.with_entities(Product.account_id).all():
        account_counts[acc_id] = account_counts.get(acc_id, 0) + 1
    names = account_names(db)
    account_list = [] if _is_member(db, operator_id) else [
        {"accountId": str(acc_id) if acc_id else None,
         "name": names.get(acc_id or 0, "未标注"),
         "count": count}
        for acc_id, count in sorted(account_counts.items(), key=lambda item: -item[1])
    ]
    return {"categories": category_list, "groups": group_list, "accounts": account_list,
            "total": overall}
def stats(db: Session, *, account_id: int | None = None,
          operator_id: int | None = None, account_claim_expr: Any = None,
          claim_account_id: Any = None) -> dict[str, Any]:
    base = active_query(db).filter(Product.automation_result.is_(False))
    member_view = _is_member(db, operator_id)
    if member_view:
        if account_id is not None:
            _assert_member_account_access(db, account_id, operator_id)
        base = _scope_member_products(db, base, operator_id)
        if account_claim_expr is None:
            account_claim_expr = _claim_expression(
                _claim_account_keys(db, operator_id, claim_account_id))
    base = _apply_visible_groups(db, base, operator_id=operator_id)
    if account_id is not None and not member_view:
        base = base.filter(Product.account_id == account_id)
    total = base.count()
    return {
        "totalProducts": total,
        "totalClaimed": (
            base.filter(account_claim_expr).count() if account_claim_expr is not None else
            base.filter(Product.claimed.is_(True)).count() if operator_id is None else
            base.filter(_legacy_member_claim_expression(db, operator_id)
                        if member_view else db.query(ProductClaim.id).filter(
                            ProductClaim.product_id == Product.id,
                            ProductClaim.owner_operator_id == operator_id,
                        ).exists()).count()
        ),
        "totalPublished": (
            base.filter(_formal_publish_query(db).filter(
                PublishLog.product_id == Product.id,
                PublishLog.operator_id == operator_id,
                PublishLog.account_id.in_([int(claim_account_id)]
                    if claim_account_id not in (None, "") else
                    _owned_account_ids(db, operator_id)),
                PublishLog.status == "success",
            ).exists()).count() if member_view else
            base.filter(Product.status == "published").count()
        ),
        "maxProducts": WAREHOUSE_MAX_ITEMS,
        "remaining": max(0, WAREHOUSE_MAX_ITEMS - total),
        "nearLimit": total >= WAREHOUSE_MAX_ITEMS * NEAR_LIMIT_RATIO,
    }
def _verified_automation_product_ids(db: Session):
    return (db.query(Product.id)
            .filter(
                Product.deleted_at.is_(None),
                Product.automation_result.is_(True),
                Product.draft_verified_revision == Product.revision,
                ~db.query(ImageJob.id).filter(
                    ImageJob.product_id == Product.id,
                    ImageJob.status.in_(("queued", "submitted")),
                ).exists(),
                ~db.query(DraftMark.id).filter(
                    DraftMark.account_id == Product.account_id,
                    DraftMark.detail_id == Product.detail_id,
                    DraftMark.shop_id == Product.shop_id,
                    DraftMark.text_done.is_(True),
                    DraftMark.image_done.is_(False),
                ).exists(),
            ))
def list_automation_results(db: Session, *, page: int = 1, page_size: int = 24
                            ) -> dict[str, Any]:
    if page < 1 or not 1 <= page_size <= 100:
        raise errors.validation("分页参数无效", field="page")
    query = (active_query(db).filter(Product.automation_result.is_(True))
             .filter(Product.id.in_(_verified_automation_product_ids(db))))
    total = query.count()
    rows = (query.order_by(Product.saved_at.desc(), Product.id.desc())
            .offset((page - 1) * page_size).limit(page_size).all())
    names = account_names(db)
    operators = operator_names(db)
    return {
        "items": [serialize(row, account_name=names.get(row.account_id or 0, ""),
                            operator_name=operators.get(row.operator_id or 0, ""))
                  for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
        "hasMore": page * page_size < total,
    }
def admit_automation_results(db: Session, ids: Iterable[Any], *,
                             group_id: Any = None) -> dict[str, Any]:
    wanted = list(dict.fromkeys(str(value).strip() for value in ids if str(value).strip()))
    if not wanted or len(wanted) > 100:
        raise errors.validation("请选择 1 到 100 件自动化处理结果", field="ids")
    products = [resolve_product(db, ident) for ident in wanted]
    product_ids = [product.id for product in products]
    verified_items = {
        row[0] for row in _verified_automation_product_ids(db)
        .filter(Product.id.in_(product_ids))
        .all()
    }
    already_in = [product.id for product in products
                  if not product.automation_result]
    pending = [product for product in products if product.automation_result]
    invalid = [product.id for product in pending
               if product.id not in verified_items]
    skipped = [str(pid) for pid in invalid]
    if skipped:
        logger.info("加入成品仓库跳过未处理完成的 %d 件：%s",
                    len(skipped), skipped[:10])
    products = [p for p in products
                if p.id not in set(invalid) and p.id not in set(already_in)]
    product_ids = [p.id for p in products]
    if not products:
        if already_in:
            logger.info("加入成品仓库：%d 件已在仓库中，无需重复入库",
                        len(already_in))
            return {"added": 0, "ids": [], "groupId": None, "promoted": 0,
                    "skipped": skipped,
                    "alreadyIn": [str(pid) for pid in already_in]}
        raise errors.validation(
            "选中的商品都还没处理完成（草稿未通过核验或图片还没跑完），"
            "等处理完再加入成品仓库",
            field="ids", value=skipped)
    available = stats(db)["remaining"]
    if len(products) > available:
        raise errors.AppError("WAREHOUSE_FULL", "成品仓库容量不足",
                              status=409, details={"remaining": available})
    group = None
    if group_id not in (None, ""):
        try:
            gid = int(str(group_id).strip())
        except (TypeError, ValueError):
            raise errors.validation("分组 id 必须是数字", field="groupId") from None
        group = db.get(Group, gid)
        if group is None:
            raise errors.validation("分组不存在", field="groupId")
    for product in products:
        product.automation_result = False
        if group is not None:
            product.group_id = group.id
            product.group_name = getattr(group, "name", "") or ""
    db.flush()
    promote_moved = 0
    for product in products:
        try:
            payload = (deepcopy(product.payload)
                       if isinstance(product.payload, dict) else {})
            if not payload:
                continue
            from services import image_upload
            report = image_upload.promote_payload_images(payload)
            moved = int(report.get("moved") or 0)
            product.payload = payload
            main = payload.get("imgUrls")
            if isinstance(main, list) and main:
                images_now = [str(u) for u in main if u]
                if images_now:
                    if product.images != images_now:
                        product.images = images_now
                    if str(product.cover or "") != images_now[0]:
                        product.cover = images_now[0]
            if moved:
                promote_moved += 1
                logger.info("加入成品仓库搬运图片 id=%s moved=%s", product.id, moved)
        except Exception as exc:  # noqa: BLE001 - 搬运失败不阻断入库
            logger.warning("加入成品仓库搬运图片失败 id=%s：%s",
                           getattr(product, "id", "?"), exc)
    return {"added": len(products), "ids": [str(product.id) for product in products],
            "groupId": group.id if group is not None else None,
            "promoted": promote_moved,
            "skipped": skipped,
            "alreadyIn": [str(pid) for pid in already_in]}
def _push_payload_to_miaoshou(db: Session, product: Product,
                             payload: Mapping[str, Any]) -> bool:
    try:
        from services import account_service, product_service
        account = db.get(Account, product.account_id)
        if account is None:
            return False
        client = account_service.account_client(account)
        try:
            fresh = product_service.detail_block(
                client.shop_detail(product.detail_id, product.shop_id))
            _save_processed_draft(
                client, detail_id=product.detail_id, shop_id=product.shop_id,
                oss_md5=fresh["ossMd5"], payload=dict(payload),
                original=fresh["info"],
                coverage=(payload.get("translation") or {}).get("coverage") or {},
                pricing_enabled=False)
        finally:
            client.close()
        logger.info("入库后已把图片新地址写回妙手 detailId=%s",
                    product.detail_id)
        return True
    except Exception as exc:  # noqa: BLE001 - 推不回去不影响入库
        logger.warning("入库后写回妙手失败 detailId=%s：%s",
                       getattr(product, "detail_id", "?"), exc)
        return False
def delete_automation_results(db: Session, ids: Iterable[Any]) -> dict[str, Any]:
    wanted = list(dict.fromkeys(str(v).strip() for v in ids if str(v).strip()))
    if not wanted or len(wanted) > 100:
        raise errors.validation("请选择 1 到 100 件自动化结果", field="ids")
    products = [resolve_product(db, ident) for ident in wanted]
    invalid = [str(p.id) for p in products if not p.automation_result]
    if invalid:
        raise errors.validation(
            "部分商品已加入成品仓库，请到商品列表里删除",
            field="ids", value=invalid)
    from models.image_job import ImageJob
    product_ids = [p.id for p in products]
    removed_jobs = (db.query(ImageJob)
                    .filter(ImageJob.product_id.in_(product_ids))
                    .delete(synchronize_session=False))
    removed_items = (db.query(AutomationRunItem)
                     .filter(AutomationRunItem.product_id.in_(product_ids))
                     .delete(synchronize_session=False))
    now = now_ts()
    for p in products:
        p.deleted_at = now
    db.flush()
    return {"deleted": len(products), "items": int(removed_items or 0),
            "jobs": int(removed_jobs or 0)}
def detail(db: Session, ident: Any, *, include_payload: bool = False,
           operator_id: int | None = None, claim_account_id: Any = None) -> dict[str, Any]:
    product = resolve_product(db, ident)
    _assert_member_product_access(db, product, operator_id)
    names = account_names(db)
    operators = operator_names(db)
    member_view = _is_member(db, operator_id)
    account_claim_keys = _claim_account_keys(db, operator_id, claim_account_id)
    owned_accounts = (([int(claim_account_id)] if claim_account_id not in (None, "") else
                       _owned_account_ids(db, int(operator_id))) if member_view else [])
    claim = None
    if operator_id is not None and (not member_view or account_claim_keys is None):
        claim_query = db.query(ProductClaim).filter(
            ProductClaim.product_id == product.id,
            ProductClaim.owner_operator_id == operator_id,
        )
        if member_view and account_claim_keys is None and product.account_id is not None:
            claim_query = None
        claim = claim_query.one_or_none() if claim_query is not None else None
    own_publish_log = (_latest_operator_publish_logs(
        db, operator_id, [product.id], owned_accounts).get(product.id) if member_view else None)
    successful_publish_shops = (_successful_operator_publish_shops(
        db, operator_id, [product.id], owned_accounts) if member_view else {})
    body = serialize(product, account_name=names.get(product.account_id or 0, ""),
                     include_payload=include_payload,
                     operator_name=operators.get(product.operator_id or 0, ""),
                     claim=claim, operator_id=operator_id,
                     member_view=member_view, publish_log=own_publish_log,
                      account_claim=_claim_record(product, account_claim_keys),
                      collected=_visible_collected(product, account_claim_keys),
                     published_shop_ids=successful_publish_shops.get(product.id, []),
                     has_successful_publish=product.id in successful_publish_shops)
    history_query = _formal_publish_query(db).filter(PublishLog.product_id == product.id)
    if member_view:
        history_query = history_query.filter(
            PublishLog.operator_id == operator_id,
            PublishLog.account_id.in_(owned_accounts),
        )
    history = history_query.order_by(
        PublishLog.requested_at.desc()).limit(20).all()
    jobs_query = db.query(ImageJob).filter(ImageJob.product_id == product.id)
    if member_view:
        jobs_query = jobs_query.filter(ImageJob.operator_id == operator_id)
    jobs = jobs_query.order_by(ImageJob.created_at.desc()).limit(20).all()
    return {
        "product": body,
        "publishHistory": [{
            "logId": str(row.id),
            "shopId": row.shop_id,
            "shopName": row.shop_name,
            "status": row.status,
            "reason": row.reason,
            "mode": row.mode,
            "requestedAt": row.requested_at,
            "finishedAt": row.finished_at,
            "platformItemId": row.platform_item_id,
        } for row in history],
        "imageJobs": [{
            "id": row.id,
            "source": row.source,
            "status": row.status,
            "reservedMilliyuan": int(row.reserved_milliyuan or 0),
            "filename": row.filename or None,
            "createdAt": row.created_at,
        } for row in jobs],
    }
def claim_product(db: Session, ident: Any, owner_operator_id: int) -> ProductClaim:
    product = resolve_product(db, ident)
    _assert_member_product_access(db, product, owner_operator_id)
    if product.automation_result:
        raise errors.validation("自动化结果加入成品仓库后才能认领", field="id")
    existing = db.query(ProductClaim).filter(
        ProductClaim.product_id == product.id,
        ProductClaim.owner_operator_id == owner_operator_id,
    ).one_or_none()
    if existing is not None:
        existing.status = "claimed"
        existing.claimed_at = now_ts()
        return existing
    row = ProductClaim(product_id=product.id, owner_operator_id=owner_operator_id)
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
        return row
    except IntegrityError:
        existing = db.query(ProductClaim).filter(
            ProductClaim.product_id == product.id,
            ProductClaim.owner_operator_id == owner_operator_id,
        ).one_or_none()
        if existing is None:
            raise
        return existing
def apply_category(db: Session, product: Product, *, category_id: Any = None,
                   cid: Any = None, name: str | None = None,
                   set_category: bool = False, site: str = "") -> None:
    if cid not in (None, ""):
        cid_text = str(cid).strip()
        row = category_service.find_by_cid(db, cid_text, site=site,
                                          account_id=product.account_id)
        if row is not None and not row.is_leaf:
            raise errors.AppError(errors.CATEGORY_NOT_LEAF,
                                  f"类目「{row.name_cn or row.name}」不是叶子类目，不能保存商品",
                                  status=422, details={"cid": row.cid, "path": row.path})
        product.cid = cid_text
        product.category_id = row.id if row is not None else None
        product.category_name = (str(name).strip() if name else
                                 (category_service.label_of(db, cid_text, site=site,
                                                            account_id=product.account_id)
                                  or f"类目 {cid_text}"))
        payload = product.payload if isinstance(product.payload, dict) else {}
        payload = dict(payload)
        payload["cid"] = cid_text
        product.payload = payload
        return
    if category_id not in (None, ""):
        text = str(category_id)
        if not text.isdigit():
            raise errors.validation("categoryId 必须是数字", field="categoryId", value=category_id)
        row = db.query(Category).filter(Category.id == int(text)).one_or_none()
        if row is None:
            raise errors.not_found(f"类目 {category_id} 不存在", categoryId=text)
        if not row.is_leaf:
            raise errors.AppError(errors.CATEGORY_NOT_LEAF,
                                  f"类目「{row.name_cn or row.name}」不是叶子类目，不能保存商品",
                                  status=422, details={"cid": row.cid, "path": row.path})
        product.category_id = row.id
        product.cid = row.cid
        product.category_name = str(name).strip() if name else (row.name_cn or row.name)
        payload = dict(product.payload or {})
        payload["cid"] = row.cid
        product.payload = payload
        return
    if set_category:
        product.category_id = None
        product.cid = ""
        product.category_name = ""
def apply_group(db: Session, product: Product, *, group_id: Any = None,
                set_group: bool = False) -> None:
    if set_group and group_id in (None, ""):
        product.group_id = None
        product.group_name = ""
        return
    if group_id in (None, ""):
        return
    text = str(group_id)
    if not text.isdigit():
        raise errors.validation("groupId 必须是数字", field="groupId", value=group_id)
    row = db.query(Group).filter(Group.id == int(text)).one_or_none()
    if row is None:
        raise errors.not_found(f"分组 {group_id} 不存在", groupId=text)
    product.group_id = row.id
    product.group_name = row.name
def bump_revision(product: Product) -> int:
    product.revision = int(product.revision or 0) + 1
    return product.revision
def _conflict(db: Session, product: Product, expected: int, actual: int,
              action: str) -> errors.AppError:
    last_editor = operator_names(db).get(product.operator_id or 0) or "另一个人"
    hint = f"这件商品在你{action}期间被 {last_editor} 改过，请刷新后重试"
    logger.info("版本冲突 product=%s expected=%s actual=%s by=%s",
                product.id, expected, actual, last_editor)
    return errors.revision_conflict(
        f"商品已被他人修改（当前版本 {actual}，你手上是 {expected}）",
        expected=expected, actual=actual, hint=hint)
def revision_guard(db: Session, product: Product, expected_revision: int | None,
                   *, action: str = "修改") -> None:
    if expected_revision is None:
        bump_revision(product)
        return
    expected = int(expected_revision)
    actual = int(product.revision or 0)
    if expected != actual:
        raise _conflict(db, product, expected, actual, action)
    result = db.execute(
        sql_update(Product)
        .where(Product.id == product.id, Product.revision == expected)
        .values(revision=expected + 1))
    if result.rowcount != 1:
        latest = db.execute(
            select(Product.revision).where(Product.id == product.id)).scalar()
        raise _conflict(db, product, expected, int(latest or 0), action)
    product.revision = expected + 1
def review_product_quality(db: Session, ident: Any, *, weight_kg: float,
                           package_length: float, package_width: float,
                           package_height: float, source: str, evidence: str,
                           operator_id: int, operator_name: str,
                           expected_revision: int) -> dict[str, Any]:
    from core.utils import now_ts
    product = resolve_product(db, ident)
    revision_guard(db, product, expected_revision, action="核验商品重量和尺寸")
    payload = dict(product.payload) if isinstance(product.payload, dict) else {}
    dimensions = {
        "packageLength": float(package_length),
        "packageWidth": float(package_width),
        "packageHeight": float(package_height),
    }
    payload["weight"] = float(weight_kg)
    payload.update(dimensions)
    product.payload = payload
    site = str(product.site or payload.get("site") or "")
    product.quality_review = {
        "verifiedRevision": int(product.revision or 0),
        "weightKg": float(weight_kg),
        "packageDimensions": dimensions,
        "source": source.strip(),
        "evidence": evidence.strip(),
        "site": site,
        "verifiedAt": now_ts(),
        "verifiedByOperatorId": operator_id,
        "verifiedByOperatorName": operator_name,
    }
    product.operator_id = operator_id
    if product.automation_result and product.draft_verified_revision is not None:
        product.draft_verified_revision = int(product.revision or 0)
    db.flush()
    return {"id": str(product.id), "revision": int(product.revision),
            "qualityReview": product.quality_review}
def update(db: Session, ident: Any, *, category_id: Any = None, cid: Any = None,
           name: str | None = None, group_id: Any = None, title: str | None = None,
           set_category: bool = False, set_group: bool = False,
           operator_id: int | None = None,
           expected_revision: int | None = None) -> dict[str, Any]:
    if not any([set_category, set_group, title is not None]):
        raise errors.validation("至少提供一个要修改的字段（categoryId / cid / groupId / title）")
    product = resolve_product(db, ident)
    revision_guard(db, product, expected_revision)
    if cid not in (None, "") or set_category:
        apply_category(db, product, category_id=category_id, cid=cid, name=name,
                       set_category=set_category, site=product.site)
    if set_group:
        apply_group(db, product, group_id=group_id, set_group=True)
    if title is not None:
        text = str(title).strip()
        if not 1 <= len(text) <= 255:
            raise errors.validation("标题长度必须在 1 到 255 之间", field="title",
                                    value=len(text))
        from services import word_service as _words
        words = _words.matcher(db)
        _cleaned, removed = _words.clean_title(text, words)
        if removed:
            raise errors.validation(
                "标题仍含违规词，请先清理：" + "、".join(removed),
                field="title", value=removed)
        product.title = text
        payload = dict(product.payload or {})
        payload["title"] = text
        product.payload = payload
    product.operator_id = operator_id
    product.updated_at = now_ts()
    if product.automation_result and product.draft_verified_revision is not None:
        product.draft_verified_revision = int(product.revision or 0)
    db.flush()
    names = account_names(db)
    operators = operator_names(db)
    return {
        "product": serialize(product, account_name=names.get(product.account_id or 0, ""),
                             operator_name=operators.get(product.operator_id or 0, "")),
        "facets": facets(db),
    }
def batch_category(db: Session, *, ids: Iterable[Any], category_id: Any = None,
                   cid: Any = None, name: str | None = None, group_id: Any = None,
                   set_category: bool = False, set_group: bool = False,
                   operator_id: int | None = None) -> dict[str, Any]:
    wanted = [str(item).strip() for item in ids if str(item or "").strip()]
    deduped = list(dict.fromkeys(wanted))
    if not deduped:
        raise errors.validation("请选择要修改的商品", field="ids")
    if len(deduped) > 200:
        raise errors.validation("一次最多修改 200 件商品", field="ids", value=len(deduped))
    if not (set_category or set_group):
        raise errors.validation("至少提供一个目标字段（categoryId / cid / groupId）")
    products: list[Product] = []
    missing: list[str] = []
    for ident in deduped:
        try:
            products.append(resolve_product(db, ident))
        except errors.AppError as exc:
            if exc.code == errors.NOT_FOUND:
                missing.append(ident)
                continue
            raise
    if missing:
        raise errors.not_found(f"有 {len(missing)} 件商品不存在，本次未做任何修改",
                               missing=missing)
    updated: list[dict[str, Any]] = []
    try:
        for product in products:
            if set_category:
                apply_category(db, product, category_id=category_id, cid=cid, name=name,
                               set_category=set_category, site=product.site)
            if set_group:
                apply_group(db, product, group_id=group_id, set_group=True)
            product.operator_id = operator_id
            product.updated_at = now_ts()
            bump_revision(product)
        db.flush()
    except Exception:
        db.rollback()
        raise
    for product in products:
        updated.append({
            "id": str(product.id),
            "cid": product.cid or "",
            "categoryId": str(product.category_id) if product.category_id else None,
            "categoryName": _category_display_name(product.category_name),
            "groupId": str(product.group_id) if product.group_id else None,
            "group": product.group_name or "",
        })
    return {
        "updated": len(updated),
        "requested": len(deduped),
        "failed": [],
        "products": updated,
        "facets": facets(db),
    }
def delete(db: Session, ident: Any) -> dict[str, Any]:
    product = resolve_product(db, ident)
    running = (db.query(ImageJob)
               .filter(ImageJob.product_id == product.id,
                       ImageJob.status.in_(("queued", "submitted"))).count())
    if running:
        raise errors.busy(f"该商品还有 {running} 个图片任务在跑，请等待结束后再删除",
                          runningJobs=running)
    in_flight = (db.query(PublishLog)
                 .filter(PublishLog.product_id == product.id,
                         PublishLog.status == "processing").count())
    if in_flight:
        raise errors.busy(f"该商品还有 {in_flight} 条发布记录在处理中，请稍后再删除",
                          runningJobs=in_flight)
    files_removed = _remove_result_files(db, product)
    now = now_ts()
    product.deleted_at = now
    product.updated_at = now
    product.status = "archived"
    bump_revision(product)
    db.query(PublishLog).filter(PublishLog.product_id == product.id).update(
        {PublishLog.product_id: None}, synchronize_session=False)
    db.flush()
    return {
        "deleted": True,
        "id": str(product.id),
        "key": product.warehouse_key,
        "filesRemoved": files_removed,
        "stats": stats(db),
    }
_IMAGE_FP_CACHE: dict[str, str] = {}
_IMAGE_FP_LOCK = threading.Lock()
_IMAGE_FP_CACHE_LIMIT = 512
def _image_content_fingerprint(url: str) -> str:
    text = str(url or "").strip()
    if not text.startswith(("http://", "https://")):
        return ""
    with _IMAGE_FP_LOCK:
        cached = _IMAGE_FP_CACHE.get(text)
    if cached is not None:
        return cached
    fingerprint = ""
    try:
        import io
        import urllib.request
        from PIL import Image
        request = urllib.request.Request(
            text, headers={"User-Agent": "AOHUANG-Fingerprint/1.0"})
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            raw = response.read(8 * 1024 * 1024)
        with Image.open(io.BytesIO(raw)) as image:
            small = image.convert("L").resize((32, 32))
            pixels = bytes((value * 6) // 256 for value in small.getdata())
        fingerprint = hashlib.sha256(pixels).hexdigest()[:32]
    except Exception:  # noqa: BLE001 - 取不到就当没有，调用方退回 URL 判重
        fingerprint = ""
    with _IMAGE_FP_LOCK:
        if len(_IMAGE_FP_CACHE) >= _IMAGE_FP_CACHE_LIMIT:
            _IMAGE_FP_CACHE.clear()
        _IMAGE_FP_CACHE[text] = fingerprint
    return fingerprint
def select_translatable_images(
    payload: dict[str, Any], *, main_limit: int = MAIN_IMAGE_LIMIT,
    detail_limit: int = DETAIL_IMAGE_HARD_LIMIT, sku_limit: int = MAIN_IMAGE_LIMIT,
) -> dict[str, list[str]]:
    from services import image_review_service, pre_save_check
    def _pick(urls: list[str], limit: int) -> list[str]:
        urls = list(dict.fromkeys(
            str(u) for u in urls if isinstance(u, str) and u.startswith("http")))
        if not urls:
            return []
        try:
            rows = image_review_service.analyze(urls, limit=len(urls))
        except Exception as exc:  # noqa: BLE001 - OCR 不可用退化为全部
            logger.warning("图片 OCR 筛选不可用，按全部提交翻译：%s", exc)
            return urls[:limit]
        by_url = {str(row.get("url") or ""): row for row in rows}
        failed_rows = [row for row in rows if row.get("error")]
        if rows and len(failed_rows) == len(rows):
            logger.warning(
                "图片 OCR 全部不可用（%s），本次按全部图提交翻译：%s",
                str(failed_rows[0].get("error"))[:80],
                failed_rows[0].get("reason") or "")
            return urls[:limit]
        survivors = [u for u in urls
                     if str((by_url.get(u) or {}).get("action") or "") != "remove"]
        candidates = survivors[:limit]
        picked: list[str] = []
        seen_images: set[str] = set()
        for url in candidates:
            row = by_url.get(url) or {}
            if row.get("error"):
                picked.append(url)
                continue
            action = str(row.get("action") or "")
            if action == "review":
                continue
            if action != "translate":
                continue
            fingerprint = _image_content_fingerprint(url)
            if fingerprint:
                if fingerprint in seen_images:
                    continue
                seen_images.add(fingerprint)
            else:
                if url in seen_images:
                    continue
                seen_images.add(url)
            picked.append(url)
        return picked
    main_urls = list(payload.get("imgUrls") or [])
    detail_urls = pre_save_check.extract_detail_image_urls(payload.get("notes"))
    sku_urls = [item["url"] for item in sku_image_sources(payload)]
    return {
        "main": _pick(main_urls, main_limit),
        "detail": _pick(detail_urls, detail_limit),
        "sku": _pick(sku_urls, sku_limit),
    }
def _thumb_url_of(url: Any) -> str:
    try:
        from services import image_upload
        return image_upload.thumb_url_of(str(url or ""))
    except Exception:  # noqa: BLE001 - 缩略图只是优化，取不到不影响列表
        return ""
def attach_image_translation(db: Session, product: Mapping[str, Any], *,
                             limit: int, source_images: list[str] | None = None,
                             source: str = "main", operator_id: int | None = None
                             ) -> dict[str, Any]:
    from services import image_service
    if source not in ("main", "detail", "sku"):
        raise errors.validation("source 只能是 main / detail / sku", field="source", value=source)
    images = list(dict.fromkeys(
        str(url) for url in (source_images or [])
        if isinstance(url, str) and url.startswith("http")))
    count = max(0, min(int(limit or 0), MAIN_IMAGE_LIMIT))
    selected = images[:count]
    source_name = {"main": "主图", "detail": "详情图", "sku": "SKU 图"}[source]
    if not selected:
        return {"requested": 0, "submitted": 0, "failed": 0, "jobs": [],
                "reason": f"没有可翻译的{source_name}"}
    items = [{"productId": str(product.get("id") or ""),
              "detailId": str(product.get("detailId") or ""),
              "source": source, "url": url} for url in selected]
    try:
        result = image_service.translate(db, {"items": items, "size": "1:1"},
                                        operator_id=operator_id,
                                        owner_operator_id=operator_id)
    except errors.AppError as exc:
        logger.warning("图片翻译未提交：%s", exc.message if hasattr(exc, "message") else exc)
        return {"requested": len(selected), "submitted": 0, "failed": len(selected),
                "jobs": [], "reason": getattr(exc, "message", str(exc))}
    jobs = result.get("jobs") or result.get("items") or []
    submitted = sum(1 for job in jobs if str(job.get("status") or "") != "failed")
    return {
        "requested": len(selected),
        "submitted": submitted,
        "failed": len(selected) - submitted,
        "jobs": jobs,
        "batchId": result.get("batchId"),
    }
_IMAGE_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_PUBLIC_URL_CACHE: dict[str, str] = {}
_PUBLIC_URL_LOCK = threading.Lock()
_PUBLIC_URL_CACHE_LIMIT = 512
UPLOAD_TIMEOUT = 20
def _is_image_url(value: Any) -> bool:
    return isinstance(value, str) and bool(_IMAGE_URL_RE.match(value.strip()))
def sku_image_sources(item: Any) -> list[dict[str, Any]]:
    properties = (item.get("skuPropertyList") or []) if isinstance(item, Mapping) else (item or [])
    sources: list[dict[str, Any]] = []
    if not isinstance(properties, list):
        return sources
    for property_index, prop in enumerate(properties):
        if not isinstance(prop, Mapping):
            continue
        values = prop.get("attrValueList") or []
        if not isinstance(values, list):
            continue
        for value_index, value in enumerate(values):
            if not isinstance(value, Mapping):
                continue
            base_path = f"skuPropertyList[{property_index}].attrValueList[{value_index}]"
            for field in ("imgUrl", "imageUrl"):
                image_url = value.get(field)
                if _is_image_url(image_url):
                    sources.append({
                        "path": f"{base_path}.{field}",
                        "kind": field,
                        "url": str(image_url).strip(),
                        "propertyIndex": property_index,
                        "valueIndex": value_index,
                    })
            multi = value.get("imgUrls")
            if isinstance(multi, str):
                multi = [multi]
            if isinstance(multi, list):
                for image_index, url in enumerate(multi):
                    if _is_image_url(url):
                        sources.append({
                            "path": f"{base_path}.imgUrls[{image_index}]",
                            "kind": "imgUrls",
                            "url": str(url).strip(),
                            "propertyIndex": property_index,
                            "valueIndex": value_index,
                            "imageIndex": image_index,
                        })
            supplementary = value.get("supplementarySkuImageUrls")
            if isinstance(supplementary, str):
                supplementary = [supplementary]
            if not isinstance(supplementary, list):
                continue
            for image_index, url in enumerate(supplementary):
                if _is_image_url(url):
                    sources.append({
                        "path": f"{base_path}.supplementarySkuImageUrls[{image_index}]",
                        "kind": "supplementarySkuImageUrls",
                        "url": str(url).strip(),
                        "propertyIndex": property_index,
                        "valueIndex": value_index,
                        "imageIndex": image_index,
                    })
    return sources
def rewrite_sku_image_urls(properties: Any, replacements: Mapping[str, str]) -> Any:
    result = deepcopy(properties)
    if not isinstance(result, list):
        return result
    for prop in result:
        if not isinstance(prop, dict):
            continue
        values = prop.get("attrValueList") or []
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, dict):
                continue
            image_url = value.get("imgUrl")
            if isinstance(image_url, str):
                value["imgUrl"] = replacements.get(image_url, image_url)
            image_url2 = value.get("imageUrl")
            if isinstance(image_url2, str):
                value["imageUrl"] = replacements.get(image_url2, image_url2)
            multi = value.get("imgUrls")
            if isinstance(multi, list):
                value["imgUrls"] = [
                    replacements.get(url, url) if isinstance(url, str) else url
                    for url in multi
                ]
            elif isinstance(multi, str):
                value["imgUrls"] = replacements.get(multi, multi)
            supplementary = value.get("supplementarySkuImageUrls")
            if isinstance(supplementary, str):
                value["supplementarySkuImageUrls"] = replacements.get(supplementary, supplementary)
            elif isinstance(supplementary, list):
                value["supplementarySkuImageUrls"] = [
                    replacements.get(url, url) if isinstance(url, str) else url
                    for url in supplementary
                ]
    return result
def _replace_url_list(urls: Any, replacements: Mapping[str, str]) -> tuple[list[Any], int]:
    if not isinstance(urls, list):
        return [], 0
    replaced: list[Any] = []
    hits = 0
    for url in urls:
        key = url.strip() if isinstance(url, str) else url
        if isinstance(key, str) and key in replacements:
            replaced.append(replacements[key])
            hits += 1
        else:
            replaced.append(url)
    return replaced, hits
def _public_result_url(job: ImageJob, uploader: Any = None) -> str:
    remote = str(job.result_url or "").strip()
    if remote.startswith("https://"):
        return remote
    if not job.filename:
        return ""
    key = f"{job.id}:{job.filename}"
    with _PUBLIC_URL_LOCK:
        cached = _PUBLIC_URL_CACHE.get(key)
    if cached:
        return cached
    from core.config import get_settings
    target = get_settings().image_results_dir / job.filename
    try:
        if not target.is_file():
            return ""
    except OSError:
        return ""
    try:
        if uploader is not None:
            url = uploader(target)
        else:
            from services import image_upload
            url = image_upload.upload_image(target, timeout=UPLOAD_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - 上传失败只降级，不能掀翻入仓
        logger.warning("译文图上传失败 job=%s type=%s", job.id, type(exc).__name__)
        return ""
    if not isinstance(url, str) or not url.startswith("https://"):
        return ""
    if not _url_reachable(url):
        logger.warning("译文图上传后不可访问 job=%s url=...%s", job.id, url[-32:])
        return ""
    with _PUBLIC_URL_LOCK:
        if len(_PUBLIC_URL_CACHE) >= _PUBLIC_URL_CACHE_LIMIT:
            _PUBLIC_URL_CACHE.clear()
        _PUBLIC_URL_CACHE[key] = url
    return url
def _url_reachable(url: str, timeout: float = 5.0) -> bool:
    try:
        import httpx
        with httpx.Client(timeout=timeout, follow_redirects=True,
                          verify=False) as client:
            response = client.head(url)
            if response.status_code != 200:
                return False
            length = response.headers.get("content-length")
            if length is not None and int(length) < 1024:
                return False
            return True
    except Exception:  # noqa: BLE001 - 连不上就当不可访问
        return False
def _payload_image_urls(payload: Mapping[str, Any]) -> list[str]:
    urls: list[str] = []
    main = payload.get("imgUrls")
    if isinstance(main, list):
        urls.extend(str(u) for u in main if isinstance(u, str))
    urls.extend(pre_save_check.extract_detail_image_urls(payload.get("notes")))
    for item in sku_image_sources(payload):
        url = str(item.get("url") or "")
        if url:
            urls.append(url)
    chart = payload.get("sizeChart")
    if isinstance(chart, str) and chart:
        urls.append(chart)
    color_map = payload.get("colorMap")
    if isinstance(color_map, dict):
        for entry in color_map.values():
            if isinstance(entry, str) and entry:
                urls.append(entry)
            elif isinstance(entry, dict):
                for field in ("imgUrl", "imageUrl"):
                    v = entry.get(field)
                    if isinstance(v, str) and v:
                        urls.append(v)
                multi = entry.get("imgUrls")
                if isinstance(multi, list):
                    urls.extend(str(u) for u in multi if isinstance(u, str))
                elif isinstance(multi, str) and multi:
                    urls.append(multi)
    return list(dict.fromkeys(urls))
def apply_image_results(db: Session, product: Product, payload: Any, *,
                        uploader: Any = None,
                        job_ids: list[str] | None = None) -> dict[str, Any]:
    report: dict[str, Any] = {"replaced": 0, "main": 0, "detail": 0, "sku": 0,
                              "missing": [], "error": ""}
    if not isinstance(payload, dict):
        report["error"] = "payload 不是对象，跳过图片结果回写"
        return report
    product_id = getattr(product, "id", None)
    if product_id in (None, ""):
        report["reason"] = "商品还没有 id，跳过图片结果回写"
        return report
    try:
        query = db.query(ImageJob).filter(ImageJob.product_id == product_id)
        if job_ids is not None:
            query = query.filter(ImageJob.id.in_(job_ids))
        jobs = query.order_by(ImageJob.created_at.asc()).all()
    except Exception as exc:  # noqa: BLE001 - 查库失败也不能掀翻入仓
        logger.warning("读取图片任务失败 product=%s type=%s", product_id, type(exc).__name__)
        report["error"] = "读取图片任务失败，本次未写回译文图"
        return report
    replacements: dict[str, str] = {}
    missing: list[str] = []
    try:
        for job in jobs:
            source = str(job.source_url or "").strip()
            if not _is_image_url(source):
                continue
            if not job.filename and not job.result_url:
                if source not in missing:
                    missing.append(source)
                continue
            target = _public_result_url(job, uploader)
            if target:
                replacements[source] = target
            elif source not in missing:
                missing.append(source)
    except Exception as exc:  # noqa: BLE001 - 查任务/上传失败都只降级
        logger.warning("图片结果收集失败 product=%s type=%s", product_id, type(exc).__name__)
        report.update({"missing": missing,
                       "error": f"图片结果收集失败（{type(exc).__name__}），本次按原图保存"})
        return report
    report["missing"] = missing
    if not replacements:
        return report
    try:
        from services import image_upload
        for url in _payload_image_urls(payload):
            if url in replacements:
                continue
            for source, target in list(replacements.items()):
                if image_upload.zone_equivalent(url, source):
                    replacements[url] = target
                    break
    except Exception as exc:  # noqa: BLE001 - 补齐失败按原逻辑走
        logger.warning("图片地址分区等价映射失败 product=%s：%s", product_id, exc)
    try:
        main_before = payload.get("imgUrls")
        main_after, main_hits = _replace_url_list(main_before, replacements)
        detail_before = payload.get("notes")
        detail_urls = pre_save_check.extract_detail_image_urls(detail_before)
        detail_after, detail_hits = _replace_url_list(detail_urls, replacements)
        props_before = payload.get("skuPropertyList")
        sku_sources = sku_image_sources(props_before)
        sku_urls = {source["url"] for source in sku_sources}
        sku_replacements = {url: replacements[url] for url in sku_urls if url in replacements}
        sku_hits = sum(1 for source in sku_sources if source["url"] in replacements)
        props_after = (rewrite_sku_image_urls(props_before, sku_replacements)
                       if sku_hits else props_before)
        color_before = payload.get("colorMap")
        color_after, color_hits = _replace_color_map(color_before, replacements)
    except Exception as exc:  # noqa: BLE001 - 回写失败不得影响入仓
        logger.warning("图片结果写回失败 product=%s type=%s", product_id, type(exc).__name__)
        report.update({"replaced": 0, "main": 0, "detail": 0, "sku": 0, "color": 0,
                       "error": f"图片结果写回失败（{type(exc).__name__}），本次按原图保存"})
        return report
    if main_hits:
        payload["imgUrls"] = main_after
    if detail_hits:
        payload["notes"] = pre_save_check.detail_images_only(detail_after)
    if sku_hits:
        payload["skuPropertyList"] = props_after
    if color_hits:
        payload["colorMap"] = color_after
    report.update({"replaced": main_hits + detail_hits + sku_hits + color_hits,
                   "main": main_hits, "detail": detail_hits, "sku": sku_hits,
                   "color": color_hits})
    return report
def _replace_color_map(value: Any, replacements: dict[str, str]
                       ) -> tuple[Any, int]:
    if not isinstance(value, dict) or not replacements:
        return value, 0
    hits = 0
    out: dict[str, Any] = {}
    for name, entry in value.items():
        if isinstance(entry, str):
            new = replacements.get(entry)
            if new:
                hits += 1
                out[name] = new
            else:
                out[name] = entry
        elif isinstance(entry, dict):
            copy = dict(entry)
            for field in ("imgUrl", "imageUrl"):
                cur = copy.get(field)
                if isinstance(cur, str) and cur in replacements:
                    copy[field] = replacements[cur]
                    hits += 1
            multi = copy.get("imgUrls")
            if isinstance(multi, list):
                new_list = []
                for url in multi:
                    if isinstance(url, str) and url in replacements:
                        new_list.append(replacements[url])
                        hits += 1
                    else:
                        new_list.append(url)
                copy["imgUrls"] = new_list
            elif isinstance(multi, str) and multi in replacements:
                copy["imgUrls"] = replacements[multi]
                hits += 1
            out[name] = copy
        else:
            out[name] = entry
    return out, hits
def _remove_result_files(db: Session, product: Product) -> int:
    from core.config import get_settings
    removed = 0
    results_dir = get_settings().image_results_dir
    jobs = db.query(ImageJob).filter(ImageJob.product_id == product.id).all()
    for job in jobs:
        name = job.filename or ""
        if not name:
            continue
        target = (results_dir / name).resolve()
        try:
            if target.is_file() and results_dir.resolve() in target.parents:
                target.unlink()
                removed += 1
        except OSError:
            continue
        job.filename = ""
        job.result_url = ""
    return removed
def batch_delete(db: Session, ids: Iterable[Any]) -> dict[str, Any]:
    deduped = list(dict.fromkeys([str(item).strip() for item in ids if str(item or "").strip()]))
    if not deduped:
        raise errors.validation("请选择要删除的商品", field="ids")
    if len(deduped) > 200:
        raise errors.validation("一次最多删除 200 件商品", field="ids", value=len(deduped))
    deleted: list[str] = []
    failures: list[dict[str, Any]] = []
    files = 0
    for ident in deduped:
        try:
            result = delete(db, ident)
        except errors.AppError as exc:
            failures.append({"id": ident, "code": exc.code, "reason": exc.message})
            continue
        deleted.append(result["id"])
        files += int(result["filesRemoved"])
    return {
        "deleted": deleted,
        "requested": len(deduped),
        "deletedCount": len(deleted),
        "filesRemoved": files,
        "failures": failures,
        "stats": stats(db),
    }
def _workflow_setting(db: Session, key: str, fallback: Any,
                      operator_id: int | None = None) -> Any:
    from services import setting_service
    try:
        scope_id = operator_id
        if operator_id is not None:
            from services import operator_service
            actor = operator_service.get(db, operator_id)
            if (actor is not None
                    and operator_service.role_of(actor) != operator_service.ROLE_MEMBER):
                scope_id = None
        value = setting_service.workflow_defaults(db, operator_id=scope_id).get(key)
    except Exception:  # noqa: BLE001 - 设置读坏了不该挡住入仓
        return fallback
    return fallback if value is None else value
WEIGHT_RANGE = (0.05, 5.0)
WEIGHT_AUTO_MIN = 0.4
CATEGORY_MIN_WEIGHT = {
    "拖鞋": 0.25,
    "洞洞鞋": 0.25,
    "凉鞋": 0.25,
    "凉拖": 0.25,
    "sandal": 0.25,
    "selipar": 0.25,
    "服饰": 0.2,
}
WEIGHT_HARD_MAX = 1.5
WEIGHT_LIMIT_DEFAULT = 2.0
WEIGHT_LIMIT_RANGE = (0.1, 10.0)
DIMENSION_MAX = 300
DEFAULT_PACKAGE_DIMENSIONS = {
    "packageLength": 30, "packageWidth": 20, "packageHeight": 10}
def _raw_weight_of(info: Mapping[str, Any], *, pre_increment: Any = None) -> str:
    if isinstance(pre_increment, Mapping) and pre_increment.get("before") is not None:
        return str(pre_increment.get("before"))
    return str(info.get("weight") or "")
def _copy_saved_weights(payload: dict[str, Any], previous: Mapping[str, Any]) -> None:
    if previous.get("weight") not in (None, ""):
        payload["weight"] = previous["weight"]
    saved_skus = previous.get("skuMap") if isinstance(previous.get("skuMap"), dict) else {}
    for key, sku in (payload.get("skuMap") or {}).items():
        if not isinstance(sku, dict):
            continue
        old = saved_skus.get(key) if isinstance(saved_skus.get(key), dict) else None
        if old is not None and old.get("weight") not in (None, ""):
            sku["weight"] = old["weight"]
def prepare_weight(info: dict[str, Any], increment: Any = 0.1,
                   *, category_name: Any = "", weight_limit: Any = None,
                   saved_source_weights: Mapping[str, Any] | None = None,
                   ) -> dict[str, Any]:
    try:
        amount = float(increment)
    except (TypeError, ValueError):
        amount = 0.1
    if amount < 0 or amount > 1:
        amount = 0.1
    before = info.get("weight")
    targets: list[tuple[str, dict[str, Any] | None]] = [("weight", None)]
    for key, sku in (info.get("skuMap") or {}).items():
        if isinstance(sku, dict) and str(sku.get("isDelete", "0")) != "1":
            targets.append((f"sku:{key}:weight", sku))
    parsed: dict[str, float] = {}
    skipped_increment: list[str] = []
    auto_fixed_from: Any = None
    hard_max = _weight_hard_max_for(category_name, weight_limit)
    base_min = category_min_weight(category_name)
    saved: Mapping[str, Any] = saved_source_weights or {}
    for name, sku in targets:
        raw = info.get("weight") if sku is None else sku.get("weight")
        if saved.get(name) not in (None, ""):
            raw = saved.get(name)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 0.0
        if value != value or value in (float("inf"), float("-inf")):
            value = 0.0
        if value > hard_max:
            if value <= hard_max + amount:
                parsed[name] = value
                skipped_increment.append(name)
                continue
            raise errors.unprocessable(
                f"重量异常：采集原重 {raw} kg 超过设置的原重上限 {hard_max} kg"
                f"（不含 {amount} kg 增量），已跳过不处理。"
                f"请核对妙手采集的重量是否为克/千克单位填错",
                details={"weightError": {"field": name, "value": raw,
                                         "reason": "too_heavy"}},
            )
        if value < base_min:
            if sku is None:
                auto_fixed_from = raw
            value = base_min
        parsed[name] = value
    info["weight"] = round(parsed["weight"] + amount, 6)
    for name, sku in targets[1:]:
        if sku is not None:
            sku["weight"] = round(parsed[name] + amount, 6)
    report = {"before": before, "after": info["weight"], "increment": amount}
    report["sourceWeights"] = {name: round(value, 6) for name, value in parsed.items()}
    if auto_fixed_from is not None:
        report["autoFixedFrom"] = auto_fixed_from
        report["autoFixedTo"] = base_min
    return report
def normalize_package_dimensions(value: Any = None) -> dict[str, float]:
    dimensions = dict(DEFAULT_PACKAGE_DIMENSIONS) if value is None else value
    fields = set(DEFAULT_PACKAGE_DIMENSIONS)
    if not isinstance(dimensions, Mapping) or set(dimensions) != fields:
        raise errors.unprocessable("请填写包裹长、宽、高", details={"field": "packageDimensions"})
    normalized: dict[str, float] = {}
    for field in fields:
        number = dimensions[field]
        try:
            number = float(number)
        except (TypeError, ValueError):
            raise errors.unprocessable("包裹尺寸须为 0 到 300 cm 之间的有效数字",
                                       details={"field": field}) from None
        if number != number or number in (float("inf"), float("-inf")) \
                or not 0 < number <= DIMENSION_MAX:
            raise errors.unprocessable("包裹尺寸须为 0 到 300 cm 之间的有效数字",
                                       details={"field": field, "value": dimensions[field]})
        normalized[field] = int(number) if number.is_integer() else number
    return normalized
def normalize_size_chart_url(value: Any) -> str:
    url = str(value or "").strip()
    if not url:
        return ""
    if len(url) > 2048:
        raise errors.unprocessable("请选择有效的尺码图地址")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise errors.unprocessable("尺码图须使用公开 HTTPS 图片地址")
    return url
def _price_warehouse_at_purchase(payload: Mapping[str, Any]) -> dict[str, Any]:
    from decimal import ROUND_HALF_UP, Decimal
    from services import exchange_rate
    sku_map = payload.get("skuMap")
    if not isinstance(sku_map, dict) or not sku_map:
        return dict(payload)
    site = str(payload.get("site") or "").strip().upper()
    currency = exchange_rate.currency_for_site(site) if site else "MYR"
    rate, source = exchange_rate.cached_rate(currency=currency)
    if rate is None:
        rate, source = exchange_rate.live_rate(currency=currency)
    if rate is None:
        rate = exchange_rate.fallback_rate(currency)
        source = "内置兜底"
    try:
        rate_d = Decimal(str(rate))
    except Exception:  # noqa: BLE001 - 汇率不可用时不改价，别把商品弄坏
        return dict(payload)
    if rate_d <= 0:
        return dict(payload)
    result = dict(payload)
    new_map = dict(sku_map)
    for key, sku in sku_map.items():
        if not isinstance(sku, dict) or str(sku.get("isDelete", "0")) == "1":
            continue
        purchase = sku.get("originPrice")
        if purchase in (None, ""):
            continue
        try:
            purchase_d = Decimal(str(purchase))
        except Exception:  # noqa: BLE001
            continue
        if purchase_d <= 0:
            continue
        local = (purchase_d / rate_d).quantize(Decimal("0.01"),
                                               rounding=ROUND_HALF_UP)
        entry = dict(sku)
        entry["price"] = format(local, ".2f")
        entry["priceIncludeVat"] = format(local, ".2f")
        new_map[key] = entry
    result["skuMap"] = new_map
    result["_warehousePriceRate"] = {"site": site or "MY",
                                     "currency": currency,
                                     "rate": str(rate_d),
                                     "rateSource": source}
    return result
def save_from_collect_box(db: Session, account: Account, client: MiaoshouClient, *,
                          detail_id: str, shop_id: str, language: str = "",
                          group_id: Any = None, price_template: str | None = None,
                          exchange_rate: Any = None,
                          enforce_pre_save: bool = True,
                          allow_title_review: bool = False,
                          allow_image_review: bool = False,
                          skip_image_review: bool = False,
                          operator_id: int | None = None,
                          automation_result: bool = False,
                           image_limits: Mapping[str, Any] | None = None,
                           common_detail_id: Any = None
                           ) -> dict[str, Any]:
    from services import product_service
    _limits: Mapping[str, Any] = (image_limits
                                 if isinstance(image_limits, Mapping) else {})
    key = product_key(detail_id, shop_id)
    if automation_result:
        from core.locks import hold_for_session
        _lock_key = f"automation-process:{account.id}:{key}"
        _waited = 0.0
        while True:
            try:
                hold_for_session(db, [_lock_key], blocking=False)
                break
            except Exception as exc:  # noqa: BLE001 - 只处理 BUSY，其余照抛
                from core import errors as _errors
                if str(getattr(exc, "code", "") or "") != _errors.CONFLICT_BUSY:
                    raise
                if _waited >= AUTOMATION_LOCK_WAIT_SECONDS:
                    raise
                db.rollback()
                time.sleep(AUTOMATION_LOCK_WAIT_STEP)
                _waited += AUTOMATION_LOCK_WAIT_STEP
    from services import draft_mark_service
    text_done = draft_mark_service.text_already_done(
        db, account_id=int(account.id), detail_id=str(detail_id),
        shop_id=str(shop_id), language=str(language or ""))
    if text_done:
        logger.info("文字已处理过，跳过中文清洗与翻译 detailId=%s lang=%s",
                    detail_id, language)
    existing = (db.query(Product)
                .filter(Product.account_id == account.id,
                        Product.warehouse_key == key)
                .one_or_none())
    if (automation_result and _is_member(db, operator_id)
            and existing is not None
            and (not existing.automation_result or existing.operator_id != operator_id)):
        raise errors.AppError(
            errors.FORBIDDEN,
            "该采集箱商品已关联共享成品或其他用户的处理结果，请选择另一件商品",
            status=403)
    if (automation_result and existing is not None
            and (existing.automation_images or {}).get("queued") is True):
        existing.automation_images = {
            **(existing.automation_images or {}),
            "queued": False, "completed": False,
        }
        db.flush()
    import time as _time
    _t0 = _time.monotonic()
    _marks: dict[str, float] = {"start": 0.0}
    def _mark(name: str) -> None:
        _marks[name] = (_time.monotonic() - _t0) * 1000
    try:
        response = client.shop_detail(detail_id, shop_id)
    except MiaoshouError as exc:
        from services.account_service import map_upstream_error
        raise map_upstream_error(exc) from None
    block = product_service.detail_block(response)
    info = block["info"]
    _marks["start"] = (_time.monotonic() - _t0) * 1000
    if not info:
        raise errors.not_found(f"上游查无明细 {detail_id}", detailId=str(detail_id))
    if not block["ossMd5"]:
        raise errors.unprocessable("商品详情缺少 ossMd5，请先在妙手保存一次草稿")
    from services import source_link as _source_link
    source_captured: dict[str, Any] = {}
    for candidate in (response.get("data") if isinstance(response, dict) else None,
                      response if isinstance(response, dict) else None,
                      info,
                      info.get("shopCollectItemInfo") if isinstance(info, dict) else None):
        if not isinstance(candidate, dict):
            continue
        found = _source_link.capture_from_box_row(candidate)
        if found:
            source_captured = found
            break
    if not source_captured:
        common_id = common_detail_id
        if not common_id:
            for candidate in (
                info,
                info.get("shopCollectItemInfo") if isinstance(info, dict) else None,
                response.get("data") if isinstance(response, dict) else None,
            ):
                if isinstance(candidate, dict) and candidate.get("commonCollectBoxDetailId"):
                    common_id = candidate["commonCollectBoxDetailId"]
                    break
        if common_id:
            source_captured = _source_link.capture_from_common_box(client, common_id)
            if source_captured:
                logger.info("入仓从公共采集箱补到货源 detailId=%s commonId=%s url=%s",
                            detail_id, common_id, source_captured.get("sourceUrl"))
            else:
                logger.info("入仓公共采集箱没有货源 detailId=%s commonId=%s",
                            detail_id, common_id)
        else:
            logger.info("入仓未拿到 commonCollectBoxDetailId detailId=%s"
                        "（调用方没传，详情里也没有）", detail_id)
    if source_captured:
        logger.info("入仓抓到货源 detailId=%s url=%s",
                    detail_id, source_captured.get("sourceUrl"))
    else:
        logger.info("入仓未抓到货源 detailId=%s（店铺侧和公共采集箱都没有 1688 字段）",
                    detail_id)
    translation_report: dict[str, Any] = {}
    coverage: dict[str, Any] = {}
    template = None
    if price_template:
        raw = setting_service.price_templates(
            db, operator_id=operator_id).get(str(price_template))
        if not raw:
            raise errors.AppError(errors.TEMPLATE_INVALID,
                                  f"定价模板「{price_template}」不存在",
                                  status=422, details={"field": "template"})
        if automation_result:
            template = raw
    payload = dict(info)
    cid = str(payload.get("cid") or "").strip()
    category_source = "existing" if cid else ""
    category_message = ""
    if not cid:
        kw_cid = ""
        try:
            kw_cid = category_service.fallback_by_keyword(
                db, str(payload.get("title") or ""),
                account_id=account.id, site=str(info.get("site") or ""))
        except Exception:  # noqa: BLE001 - 关键词不命中就走 AI
            kw_cid = ""
        if kw_cid:
            cid = str(kw_cid)
            category_source = "keyword"
            logger.info("类目关键词命中 detailId=%s cid=%s（跳过 AI 匹配）",
                        detail_id, cid)
    if not cid:
        try:
            resolved = category_service.resolve_category(
                db, client=client, detail_id=detail_id, shop_id=shop_id,
                info=payload, account_id=account.id,
                site=str(info.get("site") or ""))
        except errors.AppError as exc:
            resolved = {"cid": "", "source": "", "message": exc.message}
        except Exception as exc:  # noqa: BLE001 - AI 超时不该拖垮整件商品
            logger.warning("AI 类目匹配失败 detailId=%s：%s", detail_id, exc)
            resolved = {"cid": "", "source": "", "message": str(exc)[:200]}
        cid = str(resolved.get("cid") or "").strip()
        category_source = str(resolved.get("source") or "")
        category_message = str(resolved.get("message") or "")
    if cid:
        payload["cid"] = cid
    category_row = (category_service.find_by_cid(db, cid, site=str(info.get("site") or ""),
                                                 account_id=account.id)
                    if cid else None)
    already_processed = bool(existing is not None and existing.saved_at)
    increment = _workflow_setting(db, "weightIncrement", 0.1, operator_id)
    weight_limit = _workflow_setting(db, "weightLimit", WEIGHT_LIMIT_DEFAULT, operator_id)
    if already_processed and existing is not None:
        previous = existing.payload if isinstance(existing.payload, dict) else {}
        saved_source = str(previous.get("_sourceWeight") or "")
        if not saved_source:
            _copy_saved_weights(payload, previous)
            _cat_name_for_min = product_service.category_label(payload)
            _base_min = category_min_weight(_cat_name_for_min)
            try:
                _w = float(payload.get("weight") or 0)
            except (TypeError, ValueError):
                _w = 0.0
            if _w < _base_min:
                payload["weight"] = round(_base_min, 6)
            payload["_sourceWeight"] = str(previous.get("weight") or "")
            if previous.get("_sourceWeights"):
                payload["_sourceWeights"] = previous.get("_sourceWeights")
            weight_report = {"before": previous.get("weight"),
                             "after": payload.get("weight"),
                             "increment": 0, "reused": True, "sourceMissing": True}
            return weight_report  # noqa: RET504
        else:  # noqa: RET505
            weight_report = prepare_weight(
                payload, increment,
                category_name=product_service.category_label(payload),
                weight_limit=weight_limit,
                saved_source_weights=previous.get("_sourceWeights"))
            payload["_sourceWeight"] = _raw_weight_of(payload, pre_increment=weight_report)
            payload["_sourceWeights"] = weight_report.get("sourceWeights")
    else:
        weight_report = prepare_weight(
            payload, increment,
            category_name=product_service.category_label(payload),
            weight_limit=weight_limit)
        payload["_sourceWeight"] = _raw_weight_of(payload, pre_increment=weight_report)
        payload["_sourceWeights"] = weight_report.get("sourceWeights")
    _source_weight = payload.get("_sourceWeight")
    payload, _report = product_service.process_price(payload, template=template,
                                                     exchange_rate=exchange_rate)
    if template is None:
        payload = _price_warehouse_at_purchase(payload)
    if _source_weight is not None:
        payload["_sourceWeight"] = _source_weight
    if isinstance(weight_report, dict) and weight_report.get("autoFixedFrom") is not None:
        payload["weightAutoFixed"] = {
            "from": weight_report.get("autoFixedFrom"),
            "to": weight_report.get("autoFixedTo"),
        }
    _raw_dims = _workflow_setting(db, "packageDimensions", None, operator_id)
    _configured_dims = normalize_package_dimensions(_raw_dims)
    _explicit = (isinstance(_raw_dims, Mapping) and bool(_raw_dims)
                 and all(_raw_dims.get(k) not in (None, "") for k in
                         ("packageLength", "packageWidth", "packageHeight")))
    _is_legacy_default = not _explicit
    if _is_legacy_default:
        _cat_name = product_service.category_label(payload)
        _spec = category_package_spec(_cat_name) or {}
        if _spec:
            dimensions = {
                "packageLength": float(_spec["length"]),
                "packageWidth": float(_spec["width"]),
                "packageHeight": float(_spec["height"]),
            }
        else:
            dimensions = _configured_dims
    else:
        dimensions = _configured_dims
    payload.update(dimensions)
    chart_url = normalize_size_chart_url(
        _workflow_setting(db, "sizeChartUrl", "", operator_id))
    wants_chart = bool(chart_url)
    if wants_chart:
        payload["sizeChart"] = chart_url
        payload["sizeChartType"] = "image"
    _mark("before_image_store")
    image_store_report: dict[str, Any] = {}
    try:
        from services import image_store
        image_store_report = image_store.persist_payload_images(payload)
    except Exception as exc:  # noqa: BLE001 - 固化失败不该阻断入库
        logger.warning("商品图片固化失败 detailId=%s：%s", detail_id, exc)
        image_store_report = {"error": str(exc)[:200]}
    _mark("after_image_store")
    image_report: dict[str, Any] = {}
    try:
        analyzed = analyze_payload_images(payload, retry=skip_image_review)
        _mark("after_ocr")
        detail_rows = rows_index(analyzed.get("detail") or [])
        image_report["detail"] = clean_detail_images(
            payload, limit=DETAIL_IMAGE_HARD_LIMIT, rows_by_url=detail_rows)
        try:
            image_report["limits"] = apply_image_limits(
                payload,
                main_limit=int(_limits.get("main") or 0),
                detail_limit=int(_limits.get("detail") or 0),
                sku_limit=int(_limits.get("sku") or 0),
                group_id=group_id)
        except Exception as exc:  # noqa: BLE001 - 截断失败不阻断入库
            logger.warning("按设置截断图片失败 detailId=%s：%s", detail_id, exc)
        image_report["ocr"] = {key: len(value) for key, value in analyzed.items()}
    except Exception as exc:  # noqa: BLE001 - 图片清洗失败不阻断入库
        logger.warning("图片清洗失败 detailId=%s：%s", detail_id, exc)
        image_report = {"error": f"{type(exc).__name__}: {exc}"[:160]}
    requirements = None
    if cid:
        try:
            meta = client.category_metadata(
                str(info.get("site") or account.site or ""), cid, [int(shop_id)])
            requirements = category_service.extract_requirements(meta)
        except Exception:  # noqa: BLE001 - 查不到要求不等于商品不合格
            requirements = None
    from services import word_service
    words = word_service.matcher(db)
    cleaned_title, removed_words = word_service.clean_title(
        str(payload.get("title") or ""), words)
    if cleaned_title and cleaned_title != payload.get("title"):
        payload["title"] = cleaned_title
    violation_hits = product_service.scan_violation_words(
        db, " ".join(str(payload.get(k) or "") for k in ("title", "description")))
    if text_done:
        props = [p for p in (payload.get("skuPropertyList") or [])
                 if isinstance(p, dict)]
        logger.info("文字已处理过，跳过颜色/尺码清洗 detailId=%s", detail_id)
    elif not _colors_need_chinese_cleaning(payload):
        props = [p for p in (payload.get("skuPropertyList") or [])
                 if isinstance(p, dict)]
        logger.info("颜色值无中文，跳过颜色清洗 detailId=%s", detail_id)
        _spec_dropped = _drop_unrecognized_spec_values(payload)
        if _spec_dropped:
            logger.info("规格值删除 %d 档认不出的 detailId=%s",
                        _spec_dropped, detail_id)
        draft_mark_service.mark_text_done(
            account_id=int(account.id), detail_id=str(detail_id),
            shop_id=str(shop_id), language=str(language or ""))
        logger.info("存量草稿补写文字标记 detailId=%s", detail_id)
    elif _fill_spec_attr_ids(
            db, client, payload, shop_id=shop_id,
            site=str(info.get("site") or account.site or "")):
        props = _clean_color_props(payload)
        _spec_dropped = _drop_unrecognized_spec_values(payload)
        if _spec_dropped:
            logger.info("规格值删除 %d 档认不出的 detailId=%s",
                        _spec_dropped, detail_id)
    else:
        props = [p for p in (payload.get("skuPropertyList") or [])
                 if isinstance(p, dict)]
        logger.warning("类目规格 attrId 不可用，本次跳过颜色清洗 detailId=%s", detail_id)
    diagnose_issues = product_service.diagnose(payload)
    blocking = [item for item in diagnose_issues
                if item.get("severity") != "warning"]
    if blocking and enforce_pre_save:
        raise errors.unprocessable(
            "商品必要字段诊断未通过：" + "；".join(
                str(item.get("message") or item.get("code")) for item in blocking),
            diagnostics=diagnose_issues,
        )
    gate = gate_service.pre_save_gate(
        db, payload,
        allow_title_review=allow_title_review,
        allow_image_review=allow_image_review,
        skip_images=skip_image_review,
    )
    dropped_images = _drop_main_images(payload, gate.get("removeIndexes") or [])
    dropped_detail = _drop_detail_images(
        payload, (gate.get("detail") or {}).get("removeUrls") or [])
    main_urls = [str(u) for u in (payload.get("imgUrls") or [])
                 if isinstance(u, str) and u.strip()]
    unique_main = list(dict.fromkeys(main_urls))[:MAIN_IMAGE_LIMIT]
    if unique_main != payload.get("imgUrls"):
        payload["imgUrls"] = unique_main
    issues = pre_save_check.pre_save_issues(
        info, payload, coverage,
        main_limit=MAIN_IMAGE_LIMIT,
        detail_limit=DETAIL_IMAGE_HARD_LIMIT,
        package_dimensions=dimensions,
        size_chart_url=chart_url if wants_chart else "",
        process_images_enabled=True,
        image_only=False,
        pricing_enabled=template is not None,
        warehouse_purchase_pricing=(template is None),
        title_review_words=(gate.get("title") or {}).get("reviewWords") or [],
        image_review_pending=gate.get("images"),
        requirements=requirements,
    )
    standard_report: dict[str, Any] = {}
    if enforce_pre_save and isinstance(payload, dict):
        try:
            from services import product_standard
            _cat_name = product_service.category_label(payload)
            _verdict = product_standard.validate(
                payload, category_name=_cat_name,
                language=str(language or payload.get("language") or ""))
            if not _verdict["ok"]:
                _repaired, _notes = product_standard.repair(
                    payload, category_name=_cat_name,
                    language=str(language or payload.get("language") or ""))
                payload.clear()
                payload.update(_repaired)
                standard_report = {
                    "before": _verdict["issues"][:20],
                    "fixes": _notes[:20],
                }
                _again = product_standard.validate(
                    payload, category_name=_cat_name,
                    language=str(language or payload.get("language") or ""))
                if _again["ok"]:
                    issues = [
                        i for i in issues
                        if i not in set(_verdict["issues"])
                    ]
                standard_report["after"] = _again["issues"][:20]
        except Exception as exc:  # noqa: BLE001 - 修复失败不阻断入库主流程
            logger.warning("产品标准自动修复失败 detailId=%s：%s", detail_id, exc)
            standard_report = {"error": str(exc)[:200]}
    blocks = gate.get("blocks") or []
    if blocks and enforce_pre_save:
        raise errors.unprocessable(
            "保存前校验未通过：" + "；".join(str(b.get("message") or "") for b in blocks),
            issues=[str(b.get("message") or "") for b in blocks],
            blocks=blocks,
            gate=gate,
        )
    if issues and enforce_pre_save:
        raise errors.unprocessable(
            "保存前校验未通过：" + "；".join(issues),
            issues=issues,
            missingFields=coverage.get("missingFields") or [],
            categoryMessage=category_message,
        )
    _strip_null_sku_fields(payload)
    _restore_sku_key_order(payload, info)
    if not text_done and _needs_translation(payload, language) \
            and _payload_has_chinese(payload):
        translated, translation_report = product_service.translated_info(
            client, payload, language)
        coverage = translation_coverage.translation_coverage(
            info, translated, target_language=str(language or "ms"))
        translation_report = {**translation_report, "coverage": coverage}
        payload = merge_translated_fields(payload, translated, language=str(language or "ms"))
        if _has_chinese(str(payload.get("title") or "")):
            raise errors.unprocessable(
                "翻译未生效：标题仍是中文，已停止保存，请重试这一件",
                coverage=coverage,
            )
        merged_title = str(payload.get("title") or "")
        if len(merged_title) > word_service.TITLE_MAX_LEN:
            payload["title"] = merged_title[:word_service.TITLE_MAX_LEN].rsplit(" ", 1)[0]                 if " " in merged_title[:word_service.TITLE_MAX_LEN][-30:]                 else merged_title[:word_service.TITLE_MAX_LEN]
        _translated_title, _removed_after = word_service.clean_title(
            str(payload.get("title") or ""), words)
        if _removed_after:
            payload["title"] = _translated_title
            removed_words = list(removed_words or []) + list(_removed_after)
        if props:
            props = payload.get("skuPropertyList") or []
    draft_verified = False
    if enforce_pre_save:
        _mark("before_save_draft")
        upstream_payload = _strip_local_only_fields(deepcopy(payload))
        _save_processed_draft(
            client, detail_id=str(detail_id), shop_id=str(shop_id),
            oss_md5=str(block["ossMd5"]), payload=upstream_payload, original=info,
            coverage=coverage, pricing_enabled=template is not None,
            warehouse_purchase_pricing=(template is None),
            _mark_account_id=int(account.id),
            _mark_language=str(language or ""),
        )
        _mark("after_save_draft")
        text_done = True
        db.expire_all()
        draft_verified = True
    if not automation_result:
        try:
            from services import image_upload
            promote_report = image_upload.promote_payload_images(payload)
            if promote_report.get("moved"):
                logger.info("入库搬运图片到成品区 detailId=%s moved=%s failed=%s",
                            detail_id, promote_report.get("moved"),
                            promote_report.get("failed"))
        except Exception as exc:  # noqa: BLE001 - 搬运失败不阻断入库
            logger.warning("图片搬运到成品区失败 detailId=%s：%s", detail_id, exc)
            promote_report = {"error": str(exc)[:160]}
    _mark("before_build")
    key = product_key(detail_id, shop_id)
    fields = product_service.build_product(
        info=payload, detail_id=detail_id, shop_id=shop_id, account_id=account.id,
        shop_name=_shop_name(db, account, shop_id), language=language,
        category_id=category_row.id if category_row else None,
        category_name=(category_row.name_cn or category_row.name) if category_row else
        product_service.category_label(payload),
        site=str(info.get("site") or account.site or ""),
    )
    existing = (db.query(Product)
                .filter(Product.account_id == account.id,
                        Product.warehouse_key == key)
                .one_or_none())
    fields.setdefault("payload", {})
    if isinstance(fields["payload"], dict):
        fields["payload"]["translation"] = translation_report
        if props:
            fields["payload"]["skuPropertyList"] = props
        if violation_hits:
            fields["payload"]["violations"] = violation_hits
        if removed_words:
            fields["payload"]["removedWords"] = removed_words
    product = product_service.upsert_product(db, account.id, fields, warehouse_key=key)
    if automation_result:
        product.automation_images = None
    if automation_result and (existing is None or existing.automation_result):
        product.automation_result = True
    if existing is not None:
        product.claimed = existing.claimed
        product.claimed_at = existing.claimed_at
        product.claimed_shop_id = existing.claimed_shop_id
        product.status = existing.status or "ready"
        if existing.group_id:
            product.group_id = existing.group_id
            product.group_name = existing.group_name
    if group_id not in (None, ""):
        apply_group(db, product, group_id=group_id, set_group=True)
    if operator_id is not None:
        product.operator_id = operator_id
    db.flush()
    updated_payload = deepcopy(product.payload) if isinstance(product.payload, dict) else {}
    image_applied = (apply_image_results(db, product, updated_payload)
                     if not automation_result else {"replaced": 0})
    if image_applied.get("replaced"):
        product.payload = updated_payload
        images = product_service.main_images(updated_payload)
        product.images = images
        product.detail_images = product_service.detail_images(updated_payload)
        product.sku_properties = product_service.sku_properties(updated_payload)
        if images:
            product.cover = images[0]
        db.flush()
    product.draft_verified_revision = (
        int(product.revision) if draft_verified and not image_applied.get("replaced")
        else None
    )
    db.flush()
    names = account_names(db)
    operators = operator_names(db)
    body = serialize(product, account_name=names.get(product.account_id or 0, ""),
                     operator_name=operators.get(product.operator_id or 0, ""))
    body["imageApplied"] = image_applied
    body["categorySource"] = category_source
    if category_message:
        body["categoryMessage"] = category_message
    if dropped_images:
        body["droppedImages"] = dropped_images
    if dropped_detail:
        body["droppedDetailImages"] = dropped_detail
    body["payloadReview"] = payload_review(
        product, payload if isinstance(payload, dict) else {},
        coverage=coverage, issues=issues, gate=gate,
        category_source=category_source, category_message=category_message)
    body["draftSaved"] = draft_verified
    body["draftVerified"] = draft_verified
    if standard_report:
        body["standardRepair"] = standard_report
    if isinstance(image_store_report, dict) and image_store_report.get("stored"):
        body["imageStore"] = image_store_report
    try:
        from services import carrier_service as _carrier
        from services import source_link as _source
        payload_dict = payload if isinstance(payload, dict) else {}
        _added = _carrier.harvest_from_payloads(db, [payload_dict])
        if _added:
            logger.info("入仓自动补充货源链接 detailId=%s 新增=%s", detail_id, _added)
        captured = dict(source_captured or {})
        if not captured:
            captured = _source.capture_from_payload(payload_dict)
        if captured and product is not None:
            stored = deepcopy(product.payload) if isinstance(product.payload, dict) else {}
            if _source.attach_source(stored, captured):
                product.payload = stored
                db.flush()
                logger.info("入仓已记录货源链接 detailId=%s url=%s",
                            detail_id, captured.get("sourceUrl"))
    except Exception as exc:  # noqa: BLE001 - 补池失败不影响入仓
        logger.warning("入仓自动补充货源链接失败 detailId=%s：%s", detail_id, exc)
    try:
        _mark("done")
        _stages = [
            ("拉详情", _marks.get("start", 0.0)),
            ("图片固化", _marks.get("after_image_store", 0.0) - _marks.get("before_image_store", 0.0)),
            ("OCR", _marks.get("after_ocr", 0.0) - _marks.get("after_image_store", 0.0)),
            ("写回妙手", _marks.get("after_save_draft", 0.0) - _marks.get("before_save_draft", 0.0)),
            ("建库", _marks.get("done", 0.0) - _marks.get("before_build", 0.0)),
        ]
        _total = _marks.get("done", 0.0)
        _parts = " ".join(f"{_n}={_v:.0f}ms" for _n, _v in _stages if _v > 0)
        logger.info("耗时明细 detailId=%s 总=%.0fms %s", detail_id, _total, _parts)
        body["timings"] = {_n: round(_v) for _n, _v in _stages}
        body["timings"]["total"] = round(_total)
    except Exception:  # noqa: BLE001 - 计时失败绝不能影响返回
        pass
    return body
def apply_transformed_payload(db: Session, product: Product,
                              payload: dict[str, Any],
                              report: Mapping[str, Any]) -> None:
    from services import product_service
    product.payload = payload
    if report.get("title"):
        product.title = str(payload.get("title") or product.title or "")
    if report.get("images"):
        images = product_service.main_images(payload)
        product.images = images
        product.detail_images = product_service.detail_images(payload)
        if images:
            product.cover = images[0]
    from core.utils import now_ts
    product.updated_at = now_ts()
    bump_revision(product)
    db.flush()
def apply_image_limits(payload, *, main_limit=0, detail_limit=0, sku_limit=0,
                      group_id=None):
    from services import group_access, pre_save_check
    report = {}
    if sku_limit and group_access.is_restricted_group_id(group_id):
        report["colors"] = {"skipped": "受限分组不限制颜色数量"}
        sku_limit = 0
    main_raw = [u for u in (payload.get("imgUrls") or []) if isinstance(u, str)]
    main = list(dict.fromkeys(main_raw))
    if len(main) != len(main_raw):
        report["main_dedup"] = {"before": len(main_raw), "after": len(main)}
    if main_limit and main_limit > 0 and len(main) > main_limit:
        report["main"] = {"before": len(main), "after": main_limit}
        main = main[:main_limit]
    payload["imgUrls"] = main
    if detail_limit and detail_limit > 0:
        detail_raw = pre_save_check.extract_detail_image_urls(payload.get("notes"))
        detail = list(dict.fromkeys(detail_raw))
        if len(detail) != len(detail_raw):
            report["detail_dedup"] = {"before": len(detail_raw), "after": len(detail)}
        if len(detail) > detail_limit:
            report["detail"] = {"before": len(detail), "after": detail_limit}
            detail = detail[:detail_limit]
        payload["notes"] = pre_save_check.detail_images_only(detail)
    if sku_limit and sku_limit > 0:
        for prop in (payload.get("skuPropertyList") or []):
            if not isinstance(prop, dict):
                continue
            if not _is_color_property(prop):
                continue
            values = [v for v in (prop.get("attrValueList") or [])
                      if isinstance(v, dict)]
            if len(values) <= sku_limit:
                break
            kept = values[:sku_limit]
            report["colors"] = {"before": len(values), "after": len(kept)}
            prop["attrValueList"] = kept
            sku_map = payload.get("skuMap")
            if isinstance(sku_map, dict):
                dropped_text = {str(v.get("attrValue") or "").strip()
                                for v in values[sku_limit:]}
                dropped_ids = {str(v.get("attrValueId") or "").strip()
                               for v in values[sku_limit:]}
                dropped_text.discard("")
                dropped_ids.discard("")
                dropped = 0
                for key in list(sku_map.keys()):
                    parts = [x.strip() for x in str(key).split(";") if x.strip()]
                    if any(p in dropped_text or p in dropped_ids for p in parts):
                        sku_map.pop(key, None)
                        dropped += 1
                report["sku"] = {"dropped": dropped,
                                 "before": len(sku_map) + dropped,
                                 "after": len(sku_map)}
                for map_key in ("colorMap", "sizeMap"):
                    table = payload.get(map_key)
                    if not isinstance(table, dict) or not table:
                        continue
                    removed = 0
                    for label in list(table.keys()):
                        probe = str(label).strip()
                        if probe and (probe in dropped_text or probe in dropped_ids):
                            table.pop(label, None)
                            removed += 1
                    if removed:
                        report[map_key] = {"dropped": removed,
                                           "after": len(table)}
            break
    return report
_COLOR_ATTR_NAMES = ("warna", "颜色", "颜色分类", "color", "colour", "màu",
                     "màu sắc", "สี", "mau", "cor")
_COLOR_ATTR_ID = "100000"
_SIZE_ATTR_NAMES = ("尺码", "尺寸", "尺寸表", "size", "saiz", "ukuran",
                    "ขนาด", "kích thước", "kích cỡ", "サイズ")
def _is_color_property(prop: Mapping[str, Any]) -> bool:
    if str(prop.get("attrId") or "").strip() == _COLOR_ATTR_ID:
        return True
    name = str(prop.get("attrNameCn") or prop.get("attrName")
               or prop.get("propName") or "").strip().lower()
    if name:
        if name in _SIZE_ATTR_NAMES:
            return False
        for candidate in _COLOR_ATTR_NAMES:
            if name == candidate or candidate in name:
                return True
    for value in (prop.get("attrValueList") or []):
        if not isinstance(value, Mapping):
            continue
        if _is_image_url(value.get("imgUrl")):
            return True
        if _is_image_url(value.get("imageUrl")):
            return True
        if isinstance(value.get("imgUrls"), list) and any(
                _is_image_url(u) for u in value["imgUrls"]):
            return True
        supplementary = value.get("supplementarySkuImageUrls")
        if isinstance(supplementary, str) and _is_image_url(supplementary):
            return True
        if isinstance(supplementary, list) and any(
                _is_image_url(u) for u in supplementary):
            return True
    return False
def clean_detail_images(payload: dict[str, Any], *,
                       limit: int = DETAIL_IMAGE_HARD_LIMIT,
                       rows_by_url: Mapping[str, Mapping[str, Any]] | None = None
                       ) -> dict[str, Any]:
    from services import pre_save_check
    urls = pre_save_check.extract_detail_image_urls(payload.get("notes"))
    kept: list[str] = []
    seen: set[str] = set()
    dropped: list[dict[str, str]] = []
    for url in urls:
        cleaned = str(url or "").strip()
        if not cleaned:
            continue
        if cleaned in seen:
            dropped.append({"url": cleaned, "reason": "重复图片"})
            continue
        row = (rows_by_url or {}).get(cleaned) or {}
        action = str(row.get("action") or "")
        if action == "remove":
            dropped.append({"url": cleaned,
                            "reason": str(row.get("reason") or "厂家宣传/尺码图")})
            continue
        seen.add(cleaned)
        if len(kept) >= limit:
            dropped.append({"url": cleaned, "reason": f"超过详情图上限 {limit} 张"})
            continue
        kept.append(cleaned)
    payload["notes"] = pre_save_check.detail_images_only(kept)
    return {"kept": len(kept), "dropped": dropped,
            "before": len(urls), "after": len(kept)}
def analyze_payload_images(payload: dict[str, Any], *, retry: bool = False
                           ) -> dict[str, Any]:
    from services import image_review_service, pre_save_check
    def _rows(urls: list[str]) -> list[dict[str, Any]]:
        urls = [str(u) for u in urls if isinstance(u, str) and u.startswith("http")]
        if not urls:
            return []
        try:
            return image_review_service.analyze(urls, limit=len(urls), retry=retry)
        except Exception as exc:  # noqa: BLE001 - OCR 不可用不阻断入库
            logger.warning("图片 OCR 不可用，跳过内容判定：%s", exc)
            return []
    return {
        "main": _rows(list(payload.get("imgUrls") or [])),
        "detail": _rows(pre_save_check.extract_detail_image_urls(payload.get("notes"))),
        "sku": _rows([item["url"] for item in sku_image_sources(payload)]),
    }
def rows_index(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row.get("url") or ""): dict(row) for row in rows
            if isinstance(row, Mapping) and row.get("url")}
def _drop_detail_images(payload: dict[str, Any], urls: Iterable[Any]) -> int:
    from services import image_store
    notes = payload.get("notes")
    if not isinstance(notes, str) or not notes:
        return 0
    targets = [str(u) for u in urls if isinstance(u, str) and u]
    if not targets:
        return 0
    dropped = 0
    for url in dict.fromkeys(targets):
        notes, count = image_store._drop_dead_detail_image(notes, url)
        dropped += count
    if dropped:
        payload["notes"] = notes
    return dropped
def _drop_main_images(payload: dict[str, Any], indexes: Iterable[Any]) -> int:
    urls = payload.get("imgUrls")
    if not isinstance(urls, list) or not urls:
        return 0
    order = sorted({int(i) for i in indexes if isinstance(i, int) or str(i).isdigit()},
                   reverse=True)
    dropped = 0
    for index in order:
        if 0 <= index < len(urls) and len(urls) > 1:
            del urls[index]
            dropped += 1
    if dropped:
        payload["imgUrls"] = urls
    return dropped
def payload_review(product: Product, payload: Mapping[str, Any], *,
                   coverage: Mapping[str, Any] | None = None,
                   issues: Iterable[Any] | None = None,
                   gate: Mapping[str, Any] | None = None,
                   category_source: str = "",
                   category_message: str = "") -> dict[str, Any]:
    from services import product_service
    main_urls = product_service.main_images(payload)
    review = {
        "detailId": str(getattr(product, "detail_id", "") or payload.get("itemId") or ""),
        "shopId": str(getattr(product, "shop_id", "") or ""),
        "title": str(payload.get("title") or ""),
        "titleLength": len(str(payload.get("title") or "")),
        "cid": str(payload.get("cid") or ""),
        "weight": payload.get("weight"),
        "packageDimensions": {key: payload.get(key)
                              for key in ("packageLength", "packageWidth", "packageHeight")},
        "mainImageCount": len(main_urls),
        "detailImageCount": len(product_service.detail_images(payload)),
        "skuImageCount": len(sku_image_sources(payload)),
        "colors": [str(item.get("attrValue") or "")
                   for prop in (payload.get("skuPropertyList") or [])
                   if isinstance(prop, dict)
                   for item in (prop.get("attrValueList") or [])
                   if isinstance(item, dict)],
        "sizeChart": str(payload.get("sizeChart") or ""),
        "translationCoverage": dict(coverage or {}),
        "categorySource": category_source,
        "payloadHash": title_save_service.revision_of(payload),
    }
    if category_message:
        review["categoryMessage"] = category_message
    if issues:
        review["issues"] = [str(item) for item in issues]
    if gate:
        review["gate"] = {"blocks": gate.get("blocks") or [],
                          "warnings": gate.get("warnings") or []}
    return review
_TRANSLATABLE_TEXT_FIELDS = (
    "title", "oriTitle", "description",
    "keyProductFeatures", "productAttributes",
)
def merge_translated_fields(payload: dict[str, Any],
                            translated: Mapping[str, Any],
                            language: str = "ms") -> dict[str, Any]:
    merged = dict(payload)
    for field in _TRANSLATABLE_TEXT_FIELDS:
        value = translated.get(field)
        if value not in (None, "", [], {}):
            merged[field] = value
    translated_props = translated.get("skuPropertyList")
    if isinstance(translated_props, list):
        merged["skuPropertyList"] = _merge_spec_translation(
            payload.get("skuPropertyList") or [], translated_props)
    _apply_color_translation_fallback(merged, language)
    return merged
def _has_cjk(text: str) -> bool:
    return any("一" <= c <= "鿿" for c in str(text or ""))
def _deepseek_translate_colors(texts: list[str], language: str) -> dict[str, str]:
    import json as _json  # noqa: I001
    import urllib.request as _req
    from core.config import get_settings
    key = get_settings().deepseek_api_key
    if not key or not texts:
        return {}
    lang_names = {
        "ms": "Malay (Bahasa Malaysia)",
        "en": "English",
        "th": "Thai",
        "vi": "Vietnamese",
        "tl": "Filipino (Tagalog)",
        "id": "Indonesian",
        "zh": "Simplified Chinese",
    }
    lang_name = lang_names.get(str(language or "ms").lower(), "Malay (Bahasa Malaysia)")
    batch = texts[:50]
    items_json = _json.dumps(batch, ensure_ascii=False)
    prompt = (
        f"Translate the following Chinese product color names to {lang_name}. "
        "Return ONLY a JSON array of translated strings in the same order, no explanation.\n"
        f"Input: {items_json}"
    )
    body = _json.dumps({
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 512,
    }).encode("utf-8")
    request = _req.Request(
        "https://api.deepseek.com/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with _req.urlopen(request, timeout=15) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"].strip()
        start = content.find("[")
        end = content.rfind("]") + 1
        if start < 0 or end <= start:
            return {}
        translated_list: list[str] = _json.loads(content[start:end])
        if len(translated_list) != len(batch):
            return {}
        return {orig: tr for orig, tr in zip(batch, translated_list)  # noqa: B905
                if tr and str(tr).strip()}
    except Exception:  # noqa: BLE001
        return {}
def _apply_color_translation_fallback(payload: dict[str, Any], language: str) -> None:
    from services.color_map import translate_chinese_color
    still_chinese: list[tuple[dict, str]] = []
    for prop in (payload.get("skuPropertyList") or []):
        if not isinstance(prop, dict):
            continue
        dim_id = str(prop.get("attrId") or prop.get("propId") or "")
        dim_name = str(prop.get("attrName") or prop.get("propName") or "").strip().casefold()
        if dim_id not in _COLOR_DIM_IDS and dim_name not in _COLOR_DIM_NAMES:
            continue
        for val in (prop.get("attrValueList") or []):
            if not isinstance(val, dict):
                continue
            current = str(val.get("attrValue") or "")
            if not _has_cjk(current):
                continue
            translated = translate_chinese_color(current, language)
            if translated:
                val["attrValue"] = translated
            else:
                still_chinese.append((val, current))
    if still_chinese:
        originals = list(dict.fromkeys(text for _, text in still_chinese))
        ds_map = _deepseek_translate_colors(originals, language)
        for val, original in still_chinese:
            tr = ds_map.get(original)
            if tr:
                val["attrValue"] = tr
_COLOR_DIM_NAMES = ("颜色", "色彩", "color", "colour", "warna")
_SIZE_DIM_NAMES = ("尺码", "尺寸", "规格", "size", "saiz", "ukuran", "spesifikasi")
_COLOR_DIM_IDS = {"100000"}
DRAFT_SAVE_GATEWAY_RETRIES = 3
DRAFT_SAVE_GATEWAY_BACKOFF = 15.0
OTHER_SPEC_LABEL = "其他"
_SIZE_DIM_IDS = {"100007"}
def _spec_kind(name: str, attr_id: str) -> str:
    folded = name.strip().casefold().replace(" ", "")
    if attr_id in _COLOR_DIM_IDS or folded in _COLOR_DIM_NAMES:
        return "color"
    if attr_id in _SIZE_DIM_IDS or folded in _SIZE_DIM_NAMES:
        return "size"
    return ""
def _merge_spec_translation(current_props, translated_props):
    if not isinstance(current_props, list) or not isinstance(translated_props, list):
        return current_props
    merged = deepcopy(current_props)
    for cur in merged:
        if not isinstance(cur, dict):
            continue
        cur_dim = str(cur.get("attrId") or cur.get("propId") or "").strip()
        cur_name = str(cur.get("attrName") or cur.get("propName") or "").strip().casefold()
        cur_kind = _spec_kind(cur_name, cur_dim)
        twin = None
        for tp in translated_props:
            if not isinstance(tp, dict):
                continue
            t_dim = str(tp.get("attrId") or tp.get("propId") or "").strip()
            t_name = str(tp.get("attrName") or tp.get("propName") or "").strip().casefold()
            if cur_dim and t_dim == cur_dim:
                twin = tp
                break
            if not cur_dim and t_name == cur_name:
                twin = tp
                break
            if cur_kind and _spec_kind(t_name, t_dim) == cur_kind:
                twin = tp
                break
        if twin is None:
            continue
        cur_values = [v for v in (cur.get("attrValueList") or []) if isinstance(v, dict)]
        twin_values = [v for v in (twin.get("attrValueList") or []) if isinstance(v, dict)]
        if not cur_values or not twin_values:
            continue
        if len(cur_values) == len(twin_values):
            for cv, tv in zip(cur_values, twin_values):  # noqa: B905
                label = str(tv.get("attrValue") or "").strip()
                if label:
                    cv["attrValue"] = label
        else:
            by_id = {str(tv.get("attrValueId") or ""): tv for tv in twin_values
                     if str(tv.get("attrValueId") or "")}
            if by_id:
                for cv in cur_values:
                    vid = str(cv.get("attrValueId") or "")
                    tv = by_id.get(vid) if vid else None
                    if tv is None:
                        continue
                    label = str(tv.get("attrValue") or "").strip()
                    if label:
                        cv["attrValue"] = label
            else:
                for cv, tv in zip(cur_values, twin_values):  # noqa: B905
                    label = str(tv.get("attrValue") or "").strip()
                    if label:
                        cv["attrValue"] = label
    return merged
def _needs_translation(payload: Mapping[str, Any], language: str) -> bool:
    from services import product_service as _product_service
    target = str(language or _product_service.DEFAULT_LANGUAGE).strip().lower()
    if target in ("", "zh", "zh-cn", "cn", "chinese"):  # noqa: SIM103
        return False
    return True
def _fill_spec_attr_ids(db: Session, client: Any, payload: dict[str, Any], *,
                        shop_id: Any, site: str) -> dict[str, str]:
    import time as _time
    from services import carrier_service
    cid = str(payload.get("cid") or "").strip()
    if not cid:
        return {}
    attrs: dict[str, str] = {}
    for attempt in range(3):
        try:
            attrs = carrier_service.category_sale_attrs(
                client, cid, site or "MY", shop_id, strict=True)
        except Exception as exc:  # noqa: BLE001 - 拿不到就保持原样，不清洗照旧
            logger.warning("读取类目规格 attrId 失败 cid=%s（第 %d/3 次）：%s",
                           cid, attempt + 1, exc)
            attrs = {}
        if attrs:
            break
        if attempt < 2:
            _time.sleep(1.5 * (attempt + 1))
    if not attrs:
        return {}
    notes: list[str] = []
    for prop in (payload.get("skuPropertyList") or []):
        if not isinstance(prop, dict):
            continue
        name = str(prop.get("attrName") or prop.get("propName") or "").casefold()
        values = [str(av.get("attrValue") or "") for av in (prop.get("attrValueList") or [])
                  if isinstance(av, dict)]
        is_size = ("size" in name or "saiz" in name or "尺码" in name
                   or "尺寸" in name or "规格" in name or "spesifikasi" in name)
        is_color = ("color" in name or "colour" in name or "warna" in name
                    or "颜色" in name or "色彩" in name)
        if not is_size and not is_color:
            size_like = sum(1 for v in values if v and v.replace("-", "").isdigit())
            is_size = bool(values) and size_like * 2 >= len(values)
        if is_size and attrs.get("size"):
            if str(prop.get("attrId") or "") != str(attrs["size"]):
                prop["attrId"] = attrs["size"]
                notes.append("尺码 attrId→%s" % attrs["size"])  # noqa: UP031
            if attrs.get("sizeName") and prop.get("attrName") != attrs["sizeName"]:
                prop["attrName"] = attrs["sizeName"]
        elif not is_size and attrs.get("color"):
            if str(prop.get("attrId") or "") != str(attrs["color"]):
                prop["attrId"] = attrs["color"]
                notes.append("颜色 attrId→%s" % attrs["color"])  # noqa: UP031
            if attrs.get("colorName") and prop.get("attrName") != attrs["colorName"]:
                prop["attrName"] = attrs["colorName"]
    return attrs
_LOCAL_ONLY_PAYLOAD_FIELDS = (
    "colorMap", "sizeMap", "colorPropName", "sizePropName",
    "_sourceWeight", "weightAutoFixed", "weightBeforeCap",
    "_sourceWeights",
    "translation", "violations", "removedWords", "needsRecollect",
    "needsRecollectReason",
    "_droppedSkuImages",
)
def _strip_local_only_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items()
            if key not in _LOCAL_ONLY_PAYLOAD_FIELDS}
def _restore_sku_key_order(payload: dict[str, Any],
                           original: Mapping[str, Any]) -> int:
    before = payload.get("skuMap")
    if not isinstance(before, dict) or not before:
        return 0
    draft = original.get("skuMap") if isinstance(original, Mapping) else None
    if not isinstance(draft, dict) or not draft:
        return 0
    by_signature: dict[frozenset[str], str] = {}
    for key in draft:
        parts = frozenset(part for part in str(key).strip(";").split(";") if part)
        if parts:
            by_signature.setdefault(parts, str(key))
    restored: dict[str, Any] = {}
    changed = 0
    for key, value in before.items():
        parts = frozenset(part for part in str(key).strip(";").split(";") if part)
        draft_key = by_signature.get(parts)
        if draft_key and draft_key != key:
            restored[draft_key] = value
            changed += 1
        else:
            restored[key] = value
    if changed:
        payload["skuMap"] = restored
    return changed
def _strip_null_sku_fields(payload: dict[str, Any]) -> int:
    removed = 0
    sku_map = payload.get("skuMap")
    if not isinstance(sku_map, dict):
        return 0
    for key, sku in list(sku_map.items()):
        if not isinstance(sku, dict):
            continue
        cleaned = {field: value for field, value in sku.items() if value is not None}
        removed += len(sku) - len(cleaned)
        sku_map[key] = cleaned
    return removed
def _extract_size_label(raw: Any) -> str | None:
    import re as _re
    text = str(raw or "").strip()
    if not text:
        return None
    m = _re.match(
        r"^\s*((?:X{0,3}[SML])|(?:[2-5]XL)|FREE|F)\b\s*"
        r"(?:[（(]\s*(\d{1,3}\s*[-–~]?\s*\d{0,3})\s*[）)])?",
        text, _re.IGNORECASE)
    if m:
        code = m.group(1).upper()
        span = _re.sub(r"\s+", "", m.group(2) or "")
        if span and any(ch.isdigit() for ch in span):
            return f"{code}({span})"
        return code
    m = _re.search(r"(\d{1,3})\s*[-–~]\s*(\d{1,3})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    m = _re.search(r"(\d{1,3})\s*[码號号]", text)
    if m:
        return m.group(1)
    m = _re.match(r"^\s*(\d{1,3})(?!\d)", text)
    if m:
        return m.group(1)
    return None
def _first_color_word(text: str) -> str:
    import re as _re
    from services.color_service import COLOR_WORDS, MALAY_COLOR_WORDS
    english = (
        "black", "white", "grey", "gray", "red", "pink", "blue", "green",
        "yellow", "purple", "orange", "brown", "beige", "khaki", "navy",
        "silver", "gold", "rose", "wine", "cream", "apricot", "camel",
    )
    lowered = text.lower()
    best: tuple[int, str] = (-1, "")
    for word in sorted((*MALAY_COLOR_WORDS, *english), key=len, reverse=True):
        m = _re.search(rf"\b{_re.escape(word.lower())}\b", lowered)
        if m and (best[0] < 0 or m.start() < best[0]):
            best = (m.start(), word)
        if best[0] == 0:
            break
    if best[1]:
        return best[1].strip().title()
    for word in sorted(COLOR_WORDS, key=len, reverse=True):
        pos = text.find(word)
        if pos >= 0 and (best[0] < 0 or pos < best[0]):
            best = (pos, word)
    return best[1]
def _drop_unrecognized_spec_values(payload: dict[str, Any]) -> int:
    props = [p for p in (payload.get("skuPropertyList") or [])
             if isinstance(p, dict)]
    if not props:
        return 0
    dropped_ids: set[str] = set()
    dropped_count = 0
    for prop in props:
        kind = _spec_kind(str(prop.get("attrName") or ""),
                          str(prop.get("attrId") or ""))
        if kind not in {"size", "color"}:
            continue
        values = [av for av in (prop.get("attrValueList") or [])
                  if isinstance(av, dict)]
        keep: list[dict[str, Any]] = []
        drop: list[dict[str, Any]] = []
        for av in values:
            raw = str(av.get("attrValue") or "").strip()
            if kind == "size":
                label = _extract_size_label(raw)
                if label is None:
                    drop.append(av)
                    continue
                av["attrValue"] = label
            else:
                color = _first_color_word(raw)
                if not color:
                    drop.append(av)
                    continue
                av["attrValue"] = raw if len(raw) <= 50 else color
            keep.append(av)
        if not keep and drop:
            logger.warning(
                "规格维度 %s 的 %d 档全部认不出，保留原文（截断到 50 字符）",
                prop.get("attrName"), len(drop))
            for av in drop:
                av["attrValue"] = str(av.get("attrValue") or "")[:50]
            keep = drop
            drop = []
        seen: dict[str, int] = {}
        for av in keep:
            label = str(av.get("attrValue") or "").strip()
            if label not in seen:
                seen[label] = 1
                continue
            seen[label] += 1
            av["attrValue"] = f"{label}({seen[label]})"
        if not drop:
            continue
        for av in drop:
            ident = str(av.get("attrValueId") or "").strip()
            if ident:
                dropped_ids.add(ident)
            dropped_count += 1
        prop["attrValueList"] = keep
        logger.info("规格维度 %s 删除 %d 档认不出的值 detailIds=%s",
                    prop.get("attrName"), len(drop),
                    [str(a.get("attrValue"))[:20] for a in drop])
    if dropped_ids:
        sku_map = payload.get("skuMap")
        if isinstance(sku_map, dict):
            for key in list(sku_map.keys()):
                parts = [part for part in str(key).split(";") if part]
                if any(part in dropped_ids for part in parts):
                    del sku_map[key]
                    logger.info("连带删除引用已删规格值的 SKU key=%s", key)
        for prop in (payload.get("categorySaleAttrList") or []):
            if not isinstance(prop, dict):
                continue
            values = [av for av in (prop.get("attrValueList") or [])
                      if isinstance(av, dict)]
            kept = [av for av in values
                    if str(av.get("attrValueId") or "").strip() not in dropped_ids]
            if len(kept) != len(values):
                prop["attrValueList"] = kept
    return dropped_count
def _normalize_size_values(payload: dict[str, Any]) -> int:
    return _drop_unrecognized_spec_values(payload)
def _has_chinese(text: Any) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))
def _colors_need_chinese_cleaning(payload: Mapping[str, Any]) -> bool:
    if not isinstance(payload, Mapping):
        return False
    for prop in (payload.get("skuPropertyList") or []):
        if not isinstance(prop, Mapping):
            continue
        if not _is_color_property(prop):
            continue
        for value in (prop.get("attrValueList") or []):
            if isinstance(value, Mapping) and _has_chinese(value.get("attrValue")):
                return True
    return False
def _payload_has_chinese(payload: Mapping[str, Any]) -> bool:
    if not isinstance(payload, Mapping):
        return False
    if _has_chinese(payload.get("title")):
        return True
    for prop in (payload.get("skuPropertyList") or []):
        if not isinstance(prop, Mapping):
            continue
        if _has_chinese(prop.get("attrName")):
            return True
        for value in (prop.get("attrValueList") or []):
            if isinstance(value, Mapping) and _has_chinese(value.get("attrValue")):
                return True
    return False
def _clean_color_props(payload: dict[str, Any]) -> list[dict[str, Any]]:
    props = payload.get("skuPropertyList") or []
    if not isinstance(props, list):
        return []
    from services import color_service
    try:
        result = color_service.normalize_colors(payload)
    except color_service.ColorError as exc:
        raise errors.unprocessable(f"颜色处理未通过：{exc}") from None
    cleaned = result.get("properties")
    if isinstance(cleaned, list):
        payload["skuPropertyList"] = cleaned
        return cleaned
    payload["skuPropertyList"] = props
    return props
def _shop_name(db: Session, account: Account, shop_id: Any) -> str:
    from services.account_service import cached_shops
    for shop in cached_shops(account):
        if str(shop.get("shopId")) == str(shop_id):
            return str(shop.get("name") or "")
    from models.shop import Shop
    row = (db.query(Shop)
           .filter(Shop.account_id == account.id, Shop.shop_id == str(shop_id))
           .one_or_none())
    return row.name if row else ""
def _refresh_draft_oss_md5(client: Any, detail_id: str, shop_id: str) -> str:
    import services.carrier_service as _cs  # noqa: PLC0415
    for reader, args in ((getattr(client, "shop_detail", None), (detail_id, shop_id)),
                         (getattr(client, "site_detail", None), (detail_id, "MY"))):
        if reader is None:
            continue
        try:
            snapshot = reader(*args)
        except Exception:  # noqa: BLE001 - 读不到就走下一个/放弃
            continue
        block = snapshot.get("data") or {}
        md5 = block.get("ossMd5") or (block.get("shopCollectItemInfo") or {}).get("ossMd5")
        if md5:
            return str(md5)
    logger.info("刷新 ossMd5 失败 detailId=%s，沿用旧值重试", detail_id)
    return ""
def _save_processed_draft(client: MiaoshouClient, *, detail_id: str, shop_id: str,
                         oss_md5: str, payload: Mapping[str, Any],
                         original: Mapping[str, Any],
                         coverage: Mapping[str, Any],
                         pricing_enabled: bool,
                         warehouse_purchase_pricing: bool = False,
                         _mark_account_id: int = 0,
                         _mark_language: str = "") -> None:
    from services import product_service, readback_check  # noqa: I001
    from services import carrier_service
    upstream_payload: Mapping[str, Any] = payload
    try:
        upstream_payload, _spec_notes = carrier_service.normalize_spec_for_save(
            dict(payload), dict(original))
    except Exception as exc:  # noqa: BLE001 - 规范化失败退回原样，交给妙手判
        logger.warning("规格规范化失败 detailId=%s：%s", detail_id, exc)
        upstream_payload = payload
    if isinstance(upstream_payload, dict):
        carrier_service.normalize_season_attributes(upstream_payload)
    try:
        _src = str((payload.get("_sourceWeight") or "") or "").strip()
        if _src:
            try:
                _src_val = float(_src)
                if _src_val > 0:
                    upstream_payload = dict(upstream_payload)
                    upstream_payload["weight"] = _src_val
                    for _k, _sku in (upstream_payload.get("skuMap") or {}).items():
                        if isinstance(_sku, dict) and str(_sku.get("isDelete", "0")) != "1":
                            _sku["weight"] = _src_val
            except ValueError:
                pass
        from services import carrier_service
        cost_floor_retries = 0
        price_adjustments: list[dict[str, Any]] = []
        gateway_retries = 0
        while True:
            try:
                client.save_shop(detail_id, shop_id, oss_md5, upstream_payload)
                break
            except MiaoshouError as exc:
                adjustment = None
                if cost_floor_retries < carrier_service.MAX_COST_FLOOR_RETRIES:
                    adjustment = carrier_service._raise_price_to_reported_floor(
                        upstream_payload, exc)
                if adjustment is not None:
                    cost_floor_retries += 1
                    price_adjustments.append(adjustment)
                    logger.info("成本下限抬价 detailId=%s %s -> %s（第%d轮）",
                                detail_id, adjustment.get("oldPrice"),
                                adjustment.get("newPrice"), cost_floor_retries)
                    continue
                text = str(exc)
                version_conflict = ("变动" in text or "重新打开" in text
                                    or "ossmd5" in text.lower())
                retryable = (carrier_service._is_retryable_copy_error(exc)
                             or version_conflict)
                if retryable and gateway_retries < DRAFT_SAVE_GATEWAY_RETRIES:
                    gateway_retries += 1
                    pause = min(DRAFT_SAVE_GATEWAY_BACKOFF * gateway_retries, 30.0)
                    logger.info(
                        "草稿保存遇到上游抖动，%0.1f 秒后重试 detailId=%s（第%d/%d 轮）：%s",
                        pause, detail_id, gateway_retries,
                        DRAFT_SAVE_GATEWAY_RETRIES, text[:120])
                    time.sleep(pause)
                    fresh_md5 = _refresh_draft_oss_md5(client, detail_id, shop_id)
                    if fresh_md5:
                        oss_md5 = fresh_md5
                    continue
                raise
        from services import draft_mark_service
        draft_mark_service.mark_text_done(
            account_id=int(_mark_account_id), detail_id=str(detail_id),
            shop_id=str(shop_id), language=str(_mark_language or ""))
        saved = client.shop_detail(detail_id, shop_id)
        if price_adjustments:
            payload["_costFloorAdjustments"] = price_adjustments
            if isinstance(upstream_payload, dict):
                upstream_payload["_costFloorAdjustments"] = price_adjustments
    except MiaoshouError as exc:
        from services.account_service import map_upstream_error
        raise map_upstream_error(exc) from None
    actual = product_service.detail_block(saved)["info"]
    if not actual:
        raise errors.AppError(
            errors.UPSTREAM_UNKNOWN_RESULT,
            "妙手已接收保存请求，但无法读回商品详情；已阻止后续发布，请刷新核对",
            status=502,
        )
    mismatches = readback_check.readback_issues(
        upstream_payload, actual, original, coverage, pricing_enabled=pricing_enabled,
        warehouse_purchase_pricing=warehouse_purchase_pricing,
    )
    for attempt in range(2):
        if not mismatches:
            break
        time.sleep(1.5 + attempt * 1.0)
        try:
            retried = client.shop_detail(detail_id, shop_id)
        except MiaoshouError:
            break
        retried_info = product_service.detail_block(retried)["info"]
        if not retried_info:
            break
        retried_mismatches = readback_check.readback_issues(
            upstream_payload, retried_info, original, coverage,
            pricing_enabled=pricing_enabled,
            warehouse_purchase_pricing=warehouse_purchase_pricing,
        )
        if len(retried_mismatches) < len(mismatches):
            logger.info("读回重试生效 detailId=%s 第%d次 %s -> %s",
                        detail_id, attempt + 1, mismatches, retried_mismatches)
            actual = retried_info
            mismatches = retried_mismatches
    if mismatches:
        try:
            rows = readback_check.details(upstream_payload, actual, original,
                                          coverage, pricing_enabled=pricing_enabled,
                                          warehouse_purchase_pricing=warehouse_purchase_pricing)
        except Exception:
            rows = []
        logger.error("读回不一致 detailId=%s：%s", detail_id, mismatches)
        raise errors.AppError(
            errors.UPSTREAM_UNKNOWN_RESULT,
            "妙手草稿读回与处理结果不一致，已阻止后续发布",
            status=502,
            details={"mismatches": mismatches, "rows": rows},
        )
def count(db: Session) -> int:
    return active_query(db).count()
def over_limit(db: Session) -> int:
    return max(0, count(db) - WAREHOUSE_MAX_ITEMS)
def trim_overflow(db: Session, *, confirm: bool = False) -> int:
    if not confirm:
        raise errors.validation(
            "trim_overflow 会归档（软删除）最旧的商品，必须在确认后显式传 confirm=True",
            field="confirm")
    total = count(db)
    if total <= WAREHOUSE_MAX_ITEMS:
        return 0
    overflow = total - WAREHOUSE_MAX_ITEMS
    rows = (active_query(db).order_by(Product.saved_at.asc()).limit(overflow).all())
    stamp = now_ts()
    for row in rows:
        row.deleted_at = stamp
        row.status = "archived"
    db.flush()
    return len(rows)
def group_counts(db: Session, *, operator_id: int | None = None) -> dict[int, int]:
    visible = _scope_member_products(db, active_query(db), operator_id)
    rows = (visible.filter(Product.group_id.is_not(None))
            .with_entities(Product.group_id, func.count(Product.id))
            .group_by(Product.group_id).all())
    return {int(group_id): int(total) for group_id, total in rows if group_id is not None}
SOURCE_ITEM_ID_FIELDS = ("sourceItemId", "oriItemId")
def all_source_item_ids(db: Session, account_id: Any = None) -> list[str]:
    query = active_query(db)
    if account_id not in (None, ""):
        text = str(account_id)
        if text.isdigit():
            query = query.filter(Product.account_id == int(text))
        else:
            return []
    rows = (query.order_by(Product.saved_at.asc(), Product.id.asc())
            .with_entities(Product.payload).all())
    ids: list[str] = []
    for (payload,) in rows:
        if not isinstance(payload, Mapping):
            continue
        sources = payload.get("sourceList")
        if isinstance(sources, list):
            for source in sources:
                if not isinstance(source, Mapping):
                    continue
                value = str(source.get("sourceItemId") or "").strip()
                if value.isdigit():
                    ids.append(value)
        for key in SOURCE_ITEM_ID_FIELDS:
            value = str(payload.get(key) or "").strip()
            if value.isdigit():
                ids.append(value)
    return list(dict.fromkeys(ids))
