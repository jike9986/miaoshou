from __future__ import annotations
import contextlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from sqlalchemy.orm import Session
from core import errors
from core.utils import clean_text
from models.product import Product
from services import carrier_service, warehouse_service
SITE_DEFAULT = "MY"
SITE_MAX_LENGTH = 8
NAME_MAX_LENGTH = 128
PAGE_NO_DEFAULT = 1
PAGE_SIZE_DEFAULT = 20
PAGE_SIZE_MAX = 20
SOURCE_LINK_LIMIT_DEFAULT = 500
SOURCE_LINK_LIMIT_MAX = 2000
UNUSABLE_FAILED_LIMIT = carrier_service.MAX_FAILURES
_TEMPLATE_LIST_KEYS = (
    "detailList",
    "templateList",
    "priceTemplateList",
    "list",
    "records",
    "rows",
    "items",
    "dataList",
)
logger = logging.getLogger("aohuang.sync")
def _as_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None
def _int_field(value: Any, field: str, default: int) -> int:
    number = _as_int(value)
    if number is None:
        if value in (None, ""):
            return default
        raise errors.validation(f"{field} 必须是整数", field=field, value=value)
    return number
def _text_field(value: Any, field: str) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, bool) or not isinstance(value, str):
        raise errors.validation(f"{field} 必须是字符串", field=field, value=value)
    return clean_text(value)
def normalize_site(value: Any, default: str = SITE_DEFAULT) -> str:
    text = _text_field(value, "site").upper()
    if not text:
        text = str(default or "").upper()
    if not text:
        raise errors.validation("站点代码不能为空（例如 MY / SG / TH）", field="site")
    if len(text) > SITE_MAX_LENGTH or not text.isalnum():
        raise errors.validation("站点代码无效（例如 MY / SG / TH）", field="site", value=value)
    return text
def normalize_name(value: Any) -> str:
    text = _text_field(value, "name")
    if len(text) > NAME_MAX_LENGTH:
        raise errors.validation(f"模板名关键字最多 {NAME_MAX_LENGTH} 个字符",
                                field="name", value=len(text))
    return text
def normalize_page(page_no: Any, page_size: Any) -> tuple[int, int]:
    page = _int_field(page_no, "pageNo", PAGE_NO_DEFAULT)
    if page < 1:
        raise errors.validation("pageNo 必须是不小于 1 的整数", field="pageNo", value=page)
    size = _int_field(page_size, "pageSize", PAGE_SIZE_DEFAULT)
    if not 1 <= size <= PAGE_SIZE_MAX:
        raise errors.validation(f"pageSize 必须在 1 到 {PAGE_SIZE_MAX} 之间",
                                field="pageSize", value=size)
    return page, size
def template_rows(response: Mapping[str, Any]) -> tuple[list[dict[str, Any]], int]:
    data: Any = response.get("data") if isinstance(response, Mapping) else None
    rows: list[Any] = []
    if isinstance(data, list):
        rows = data
        data = {}
    elif isinstance(data, Mapping):
        for key in _TEMPLATE_LIST_KEYS:
            value = data.get(key)
            if isinstance(value, list):
                rows = value
                break
    else:
        data = {}
    items = [dict(row) for row in rows if isinstance(row, Mapping)]
    total = _as_int(data.get("total"))
    return items, total if total is not None else len(items)
def fetch_price_templates(client: Any, *, site: Any = None, name: Any = "",
                          page_no: Any = PAGE_NO_DEFAULT,
                          page_size: Any = PAGE_SIZE_DEFAULT) -> dict[str, Any]:
    code = normalize_site(site)
    keyword = normalize_name(name)
    page, size = normalize_page(page_no, page_size)
    response = client.price_templates(site=code, name=keyword,
                                      page_no=page, page_size=size)
    items, total = template_rows(response)
    return {
        "items": items,
        "total": total,
        "site": code,
        "pageNo": page,
        "pageSize": size,
    }
TEMPLATE_CACHE_TTL_ENV = "AOHUANG_TEMPLATE_CACHE_TTL"
TEMPLATE_CACHE_TTL_DEFAULT = 300.0
TEMPLATE_CACHE_MAX_ENTRIES = 64
_TEMPLATE_CACHE: Any = None
def _template_cache() -> Any:
    global _TEMPLATE_CACHE
    if _TEMPLATE_CACHE is None:
        from services.cache import get_cache, ttl_from_env
        _TEMPLATE_CACHE = get_cache(
            "price_templates", max_entries=TEMPLATE_CACHE_MAX_ENTRIES,
            default_ttl=ttl_from_env(TEMPLATE_CACHE_TTL_ENV,
                                     TEMPLATE_CACHE_TTL_DEFAULT))
    return _TEMPLATE_CACHE
def upstream_template_rows(db: Session, *, site: Any = None,
                           account_id: Any = None,
                           credentials: Any = None,
                           refresh: bool = False
                           ) -> tuple[list[dict[str, Any]], str]:
    from services import account_service
    from services import price_template as price_template_service
    from services.cache import ttl_from_env
    from services.miaoshou import MiaoshouError
    try:
        code = normalize_site(site)
    except errors.AppError as exc:
        return [], exc.message
    try:
        account = account_service.resolve_account(db, account_id, credentials)
    except errors.AppError as exc:
        return [], exc.message
    key = f"acct:{getattr(account, 'id', 0)}:{code}"
    store = _template_cache()
    ttl = ttl_from_env(TEMPLATE_CACHE_TTL_ENV, TEMPLATE_CACHE_TTL_DEFAULT)
    if not refresh:
        cached = store.get(key)
        if isinstance(cached, list):
            return [dict(row) for row in cached if isinstance(row, Mapping)], ""
    client = account_service.account_client(account)
    try:
        raw = client.price_templates(site=code, name="", page_no=PAGE_NO_DEFAULT,
                                     page_size=PAGE_SIZE_MAX)
    except MiaoshouError as exc:
        stale = store.lookup(key)
        if stale is not None and isinstance(stale.value, list):
            return ([dict(row) for row in stale.value if isinstance(row, Mapping)],
                    f"上游读取失败，返回 {int(stale.age_seconds)} 秒前的缓存：{exc}")
        return [], str(exc)
    except Exception as exc:  # noqa: BLE001 - 任何上游异常都不该让下拉空掉
        logger.warning("读取上游定价模板失败：%s", type(exc).__name__)
        return [], f"读取上游定价模板失败：{type(exc).__name__}"
    finally:
        with contextlib.suppress(Exception):  # noqa: BLE001 - 关连接失败不该掩盖上游结果
            client.close()
    rows = price_template_service.list_upstream_templates(raw)
    store.set(key, rows, ttl)
    return rows, ""
@dataclass(frozen=True)
class SourceScope:
    scan_all: bool
    idents: tuple[str, ...]
    limit: int
def plan_source_scan(*, warehouse_ids: Sequence[Any] | None = None,
                     scan_all: bool = False, limit: Any = None) -> SourceScope:
    idents: list[str] = []
    for item in warehouse_ids or ():
        text = str(item or "").strip()
        if text and text not in idents:
            idents.append(text)
    if scan_all and idents:
        raise errors.validation("warehouseIds 与 all=true 只能二选一", field="all")
    if not scan_all and not idents:
        raise errors.validation(
            "请提供 warehouseIds，或给 all=true 扫描全部未删除商品",
            field="warehouseIds")
    cap = _int_field(limit, "limit", SOURCE_LINK_LIMIT_DEFAULT)
    if not 1 <= cap <= SOURCE_LINK_LIMIT_MAX:
        raise errors.validation(f"limit 必须在 1 到 {SOURCE_LINK_LIMIT_MAX} 之间",
                                field="limit", value=cap)
    if not scan_all and len(idents) > cap:
        raise errors.validation(
            f"warehouseIds 最多一次 {cap} 个（可用 limit 放宽，上限 {SOURCE_LINK_LIMIT_MAX}）",
            field="warehouseIds", value=len(idents))
    return SourceScope(scan_all=scan_all, idents=tuple(idents), limit=cap)
def _resolve_products(db: Session, idents: Sequence[str]) -> list[Product]:
    products: list[Product] = []
    missing: list[str] = []
    for ident in idents:
        try:
            products.append(warehouse_service.resolve_product(db, ident))
        except errors.AppError as exc:
            if exc.code != errors.NOT_FOUND:
                raise
            missing.append(ident)
    if missing:
        raise errors.not_found(
            f"有 {len(missing)} 件商品不在仓库里：{'、'.join(missing[:5])}",
            missing=missing)
    return products
def _scan_products(db: Session, *, limit: int) -> list[Product]:
    return (db.query(Product)
            .filter(Product.deleted_at.is_(None))
            .order_by(Product.saved_at.desc(), Product.id.desc())
            .limit(limit)
            .all())
def _pool_rows(db: Session) -> list[dict[str, Any]]:
    pool = carrier_service.list_links(db)
    links = pool.get("links") if isinstance(pool.get("links"), list) else []
    return [dict(item) for item in links if isinstance(item, Mapping)]
def _is_usable(row: Mapping[str, Any]) -> bool:
    try:
        failed = int(row.get("failed") or 0)
    except (TypeError, ValueError):
        failed = 0
    return failed < UNUSABLE_FAILED_LIMIT
def _source_account_client(db: Session):
    from services import account_service
    account = account_service.current_account(db)
    if account is None:
        return None, None
    try:
        return account_service.client_for(db, account.id)
    except Exception as exc:  # noqa: BLE001 - 账号没配好就当没有上游
        logger.warning("取妙手客户端失败，跳过采集箱回收：%s", exc)
        return None, None
def harvest_source_links(db: Session, scope: SourceScope) -> dict[str, Any]:
    if scope.scan_all:
        products = _scan_products(db, limit=scope.limit)
    else:
        products = _resolve_products(db, scope.idents)
    payloads = [product.payload for product in products
                if isinstance(product.payload, dict) and product.payload]
    added = carrier_service.harvest_from_payloads(db, payloads)
    box_rows = 0
    try:
        account, client = _source_account_client(db)
        if client is not None:
            listing = client.common_box_list(page_no=1, page_size=20)
            rows = (listing.get("data") or {}).get("detailList") or []
            box_rows = len(rows)
            added += carrier_service.harvest_from_common_box(db, rows)
            client.close()
    except Exception as exc:  # noqa: BLE001 - 采集箱拿不到不影响仓库已回收的部分
        logger.warning("从公共采集箱回收货源链接失败：%s", exc)
    rows_all = _pool_rows(db)
    usable = [row for row in rows_all if _is_usable(row)]
    result = {
        "scanned": len(products),
        "added": added,
        "boxRows": box_rows,
        "total": len(rows_all),
        "usable": len(usable),
    }
    logger.info("货源链接回收 scanned=%d payloads=%d boxRows=%d added=%d total=%d usable=%d",
                result["scanned"], len(payloads), box_rows, added,
                result["total"], result["usable"])
    return result
def sync_price_templates(db: Session, *, site: Any = None, account_id: Any = None,
                         template_name: Any = "", save: bool = False,
                         client: Any = None,
                         operator_id: int | None = None) -> dict[str, Any]:
    from services import price_template as price_template_service
    from services import setting_service
    code = normalize_site(site)
    account = account_id
    if client is None:
        from services import account_service
        account_obj = account_service.resolve_account(db, account_id, None)
        account = account_obj.id
        client = account_service.account_client(account_obj)
        owns_client = True
    else:
        owns_client = False
    try:
        raw = client.price_templates(site=code, name="", page_no=PAGE_NO_DEFAULT,
                                     page_size=PAGE_SIZE_MAX)
        templates = price_template_service.list_upstream_templates(raw)
        try:
            defaults = client.price_site_defaults()
        except Exception as exc:  # noqa: BLE001 - 拿不到默认费率不该让同步整体失败
            logger.warning("站点默认费率获取失败：%s", type(exc).__name__)
            defaults = {}
        stored = None
        if template_name:
            stored = setting_service.price_templates(
                db, operator_id=operator_id).get(str(template_name))
        if stored is None:
            selected = setting_service.selected_templates(db)
            current = (selected.get("accounts") or {}).get(str(account or ""))
            if current:
                stored = setting_service.price_templates(
                    db, operator_id=operator_id).get(str(current))
        merged = price_template_service.merge_from_upstream(
            raw, stored, defaults, template_name=template_name)
    finally:
        if owns_client:
            with contextlib.suppress(Exception):  # noqa: BLE001 - 关连接失败不该影响合并结果
                client.close()
    result: dict[str, Any] = {
        "synced": True,
        "upstreamCount": len(templates),
        "templates": templates,
        "merged": merged,
        "selected": merged.get("name"),
        "saved": False,
    }
    result["missingRateFields"] = [
        field for field in (
            "vatChargePercent", "paymentChargePercent", "platformCommissionPercent",
            "bcpChargePercent", "withdrawChargePercent", "sfpChargePercent",
            "affiliateChargePercent", "lastMileFreightServiceTaxPercent",
            *price_template_service.EXTRA_CHARGE_FIELDS,
        )
        if merged.get(field) in (None, "")
    ]
    if save:
        setting_service.save_template(db, merged, operator_id=operator_id)
        setting_service.select_template(db, merged["name"], str(account or ""))
        setting_service.set_miaoshou_selected(db, merged["name"], str(account or ""))
        db.commit()
        result["saved"] = True
    return result
