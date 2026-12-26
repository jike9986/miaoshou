from __future__ import annotations
from collections.abc import Callable, Mapping
from typing import Any
from core import errors
from services import account_service
from services.cache import TTLCache, get_cache, ttl_from_env
from services.miaoshou import MiaoshouError
REFERENCE_CACHE_TTL_ENV = "AOHUANG_REFERENCE_CACHE_TTL"
REFERENCE_CACHE_TTL_DEFAULT = 300.0
REFERENCE_CACHE_MAX_ENTRIES = 256
BRAND_MAX_PAGES = 20
_CACHE: TTLCache | None = None
class UpstreamUnsupported(RuntimeError):
    def __init__(self, reason: str, *, code: str = "", message: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code
        self.message = message
def _cache() -> TTLCache:
    global _CACHE
    if _CACHE is None:
        _CACHE = get_cache("reference", max_entries=REFERENCE_CACHE_MAX_ENTRIES,
                           default_ttl=REFERENCE_CACHE_TTL_DEFAULT)
    return _CACHE
def cache_ttl() -> float:
    return ttl_from_env(REFERENCE_CACHE_TTL_ENV, REFERENCE_CACHE_TTL_DEFAULT)
def account_prefix(account: Any) -> str:
    return f"acct:{getattr(account, 'id', 0)}:"
def parse_shop_id(value: Any) -> int:
    text = str(value or "").strip()
    if not text:
        raise errors.validation("缺少 shopId 参数", field="shopId")
    try:
        number = int(text)
    except (TypeError, ValueError):
        raise errors.validation("shopId 必须是整数", field="shopId",
                                value=value) from None
    if number <= 0:
        raise errors.validation("shopId 必须是正整数", field="shopId", value=number)
    return number
def parse_shop_ids(value: Any) -> list[int]:
    if value in (None, ""):
        raise errors.validation("缺少 shopIds 参数", field="shopIds")
    parts: list[str] = []
    if isinstance(value, (list, tuple)):
        for item in value:
            parts.extend(str(item).split(","))
    else:
        parts.extend(str(value).split(","))
    result: list[int] = []
    for part in parts:
        text = part.strip()
        if not text:
            continue
        try:
            number = int(text)
        except (TypeError, ValueError):
            raise errors.validation("shopIds 必须是逗号分隔的整数",
                                    field="shopIds", value=value) from None
        if number <= 0:
            raise errors.validation("shopIds 必须是正整数", field="shopIds",
                                    value=number)
        if number not in result:
            result.append(number)
    if not result:
        raise errors.validation("缺少 shopIds 参数", field="shopIds")
    return result
def parse_cid(value: Any) -> int:
    text = str(value or "").strip()
    if not text:
        raise errors.validation("缺少 cid 参数", field="cid")
    try:
        number = int(text)
    except (TypeError, ValueError):
        raise errors.validation("cid 必须是整数", field="cid", value=value) from None
    if number <= 0:
        raise errors.validation("cid 必须是正整数", field="cid", value=number)
    return number
_UNSUPPORTED_CODES = {"notsupport", "unsupported", "not_support", "not_open"}
_UNSUPPORTED_HINTS = ("不支持", "暂不支持", "未开通", "未开放", "无权限",
                      "没有权限", "not support", "unsupported", "not authorized")
def unsupported_reason(exc: MiaoshouError) -> str | None:
    code = str(getattr(exc, "code", "") or "").strip().lower()
    text = str(exc).lower()
    if code in _UNSUPPORTED_CODES:
        return "上游不支持该查询"
    for hint in _UNSUPPORTED_HINTS:
        if hint.lower() in text:
            return f"上游不支持该查询：{exc}"
    return None
def _load(loader: Callable[[], Any]) -> Any:
    try:
        return loader()
    except MiaoshouError as exc:
        reason = unsupported_reason(exc)
        if reason is not None:
            raise UpstreamUnsupported(reason, code=exc.code,
                                     message=str(exc)) from None
        raise
def cached(account: Any, key: str, loader: Callable[[], Any], *,
           refresh: bool,
           cacheable: Callable[[Any], bool] | None = None
           ) -> tuple[Any, bool, bool, int]:
    store = _cache()
    full_key = f"{account_prefix(account)}{key}"
    ttl = cache_ttl()
    allow_store = cacheable or (lambda _value: True)
    if refresh:
        value = _load(loader)
        if allow_store(value):
            store.set(full_key, value, ttl)
        return value, False, False, 0
    entry = store.lookup(full_key)
    if entry is not None and entry.is_fresh():
        return entry.value, True, False, 0
    try:
        value = _load(loader)
    except MiaoshouError:
        if entry is None:
            raise
        return entry.value, True, True, int(entry.age_seconds)
    if allow_store(value):
        store.set(full_key, value, ttl)
    return value, False, False, 0
def envelope(account: Any, *, cached_flag: bool, degraded: bool,
             stale_seconds: int) -> dict[str, Any]:
    return {
        "accountId": str(getattr(account, "id", "")),
        "supported": True,
        "cached": bool(cached_flag),
        "degraded": bool(degraded),
        "staleSeconds": int(stale_seconds),
        "cacheTtl": int(cache_ttl()),
    }
def unsupported_envelope(account: Any, reason: str, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "accountId": str(getattr(account, "id", "")),
        "supported": False,
        "reason": reason,
        "cached": False,
        "degraded": False,
        "staleSeconds": 0,
    }
    body.update(extra)
    return body
def _data_of(response: Mapping[str, Any]) -> Mapping[str, Any]:
    data = (response or {}).get("data")
    return data if isinstance(data, Mapping) else {}
def warehouse_rows(response: Mapping[str, Any]) -> list[dict[str, Any]]:
    data = _data_of(response)
    groups = (data.get("shopWarehouseList") or data.get("list")
              or data.get("records") or [])
    rows: list[dict[str, Any]] = []
    if not isinstance(groups, list):
        return rows
    for shop in groups:
        if not isinstance(shop, Mapping):
            continue
        warehouses = shop.get("warehouseList") or []
        if not isinstance(warehouses, list):
            continue
        for warehouse in warehouses:
            if not isinstance(warehouse, Mapping):
                continue
            rows.append({
                "shopId": str(shop.get("shopId") or warehouse.get("shopId") or ""),
                "shopName": shop.get("shopName") or "",
                "site": str(shop.get("site") or "").upper(),
                "warehouseId": str(warehouse.get("warehouseId") or ""),
                "warehouseName": warehouse.get("warehouseName") or "",
                "isDefault": str(warehouse.get("isDefault")) == "1",
                "isDefaultRaw": warehouse.get("isDefault"),
                "effectStatus": warehouse.get("warehouseEffectStatus"),
                "subType": warehouse.get("warehouseSubType"),
                "inventoryRule": warehouse.get("inventoryRule"),
            })
    return rows
def brand_rows_from_items(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    return [
        {
            "brandId": str(row.get("brandId") or ""),
            "brandName": row.get("brandName") or "",
            "authorizedStatus": row.get("authorizedStatus") or "",
            "authorized": str(row.get("authorizedStatus") or "").upper() == "AUTHORIZED",
        }
        for row in items if isinstance(row, Mapping)
    ]
def brand_rows(response: Mapping[str, Any]) -> list[dict[str, Any]]:
    data = _data_of(response)
    return brand_rows_from_items(data.get("brandList") or [])
def brand_cache_key(shop_id: int, *, page_token: str = "", all_pages: bool = False,
                    name: str = "") -> str:
    return (f"brands|shop={int(shop_id)}"
            f"|all={1 if all_pages else 0}"
            f"|token={page_token or '-'}"
            f"|name={name or '-'}")
def brand_page_view(page: Mapping[str, Any], *, all_pages: bool = False) -> dict[str, Any]:
    items = page.get("items") or []
    rows = brand_rows_from_items(items)
    next_token = str(page.get("nextPageToken") or "")
    total = page.get("totalCount")
    total = total if isinstance(total, int) else None
    if all_pages:
        truncated = bool(page.get("truncated"))
        pages = int(page.get("pages") or 0)
        error = str(page.get("error") or "")
    else:
        truncated = bool(next_token)
        pages = 1
        error = ""
    return {
        "brands": rows,
        "nextPageToken": next_token or None,
        "totalCount": total,
        "truncated": truncated,
        "pages": pages,
        "complete": (not truncated) if all_pages else None,
        "error": error or None,
    }
def brand_paging(response: Mapping[str, Any]) -> dict[str, Any]:
    data = _data_of(response)
    rows = data.get("brandList") or []
    total = data.get("totalCount")
    return {
        "totalCount": total if isinstance(total, int) else None,
        "returned": len(rows) if isinstance(rows, list) else 0,
        "nextPageToken": data.get("nextPageToken") or None,
        "truncated": bool(data.get("nextPageToken")),
    }
def _pass_through(response: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    data = _data_of(response)
    rows = data.get(key) or []
    if not isinstance(rows, list):
        return []
    return [dict(row) for row in rows if isinstance(row, Mapping)]
def manufacturer_rows(response: Mapping[str, Any]) -> list[dict[str, Any]]:
    return _pass_through(response, "manufacturerList")
def responsible_rows(response: Mapping[str, Any]) -> list[dict[str, Any]]:
    return _pass_through(response, "responsiblePersonList")
def metadata_summary(response: Mapping[str, Any]) -> dict[str, Any]:
    data = _data_of(response)
    meta = data.get("categoryMetadata") or data.get("metadata") or data
    if not isinstance(meta, Mapping):
        meta = {}
    config = meta.get("categoryConfig") or {}
    if not isinstance(config, Mapping):
        config = {}
    sale_attrs = meta.get("categorySaleAttrList") or []
    product_attrs = meta.get("categoryProductAttrList") or []
    if not isinstance(sale_attrs, list):
        sale_attrs = []
    if not isinstance(product_attrs, list):
        product_attrs = []
    mandatory = [
        {"id": attr.get("attrId"), "name": attr.get("name"),
         "nameAlias": attr.get("attributeNameAlias"),
         "type": attr.get("attributeType")}
        for attr in [*sale_attrs, *product_attrs]
        if isinstance(attr, Mapping) and attr.get("isMandatory")
    ]
    return {
        "categoryConfig": dict(config),
        "saleAttributeCount": len(sale_attrs),
        "productAttributeCount": len(product_attrs),
        "mandatoryAttributes": mandatory,
        "requirements": {
            "packageDimensionRequired": config.get("packageDimensionIsRequired"),
            "manufacturerRequired": config.get("manufacturerIsRequired"),
            "responsiblePersonRequired": config.get("responsiblePersonIsRequired"),
            "sizeChartRequired": config.get("sizeChartIsRequired"),
        },
        "categorySaleAttrList": sale_attrs,
        "categoryProductAttrList": product_attrs,
    }
def price_defaults_view(response: Mapping[str, Any],
                        site: str) -> dict[str, Any]:
    data = _data_of(response)
    code = site.upper()
    def pick(key: str) -> Any:
        table = data.get(key)
        if isinstance(table, Mapping):
            return table.get(code)
        return None
    charges = pick("tiktokCbSiteAndDefaultChargePercentMap")
    view = {
        "logisticCharge": pick("siteAndBuyerLogisticDefaultChargeMap"),
        "logisticChargeCNY": pick("siteAndBuyerLogisticDefaultChargeCNYMap"),
        "platformInfrastructureCharge":
            pick("siteAndDefaultPlatformInfrastructureChargeMap"),
        "platformInfrastructureChargeCNY":
            pick("siteAndDefaultPlatformInfrastructureChargeCNYMap"),
        "platformSupportCharge": pick("siteAndDefaultPlatformSupportChargeMap"),
        "platformSupportChargeCNY": pick("siteAndDefaultPlatformSupportChargeCNYMap"),
        "chargePercent": charges if isinstance(charges, Mapping) else None,
        "fallbackChargePercent": data.get("tiktokLocalDefaultChargePercentMap")
        if isinstance(data.get("tiktokLocalDefaultChargePercentMap"), Mapping) else None,
    }
    has_any = any(value not in (None, {}) for value in view.values())
    return {
        "defaults": view if has_any else None,
        "siteConfigured": has_any,
        "allSites": data,
    }
def resolve_account_for(db: Any, account_id: Any,
                        credentials: tuple[str, str] | None) -> Any:
    return account_service.resolve_account(db, account_id, credentials)
__all__ = [
    "BRAND_MAX_PAGES",
    "UpstreamUnsupported",
    "account_prefix",
    "brand_cache_key",
    "brand_page_view",
    "brand_paging",
    "brand_rows",
    "brand_rows_from_items",
    "cache_ttl",
    "cached",
    "envelope",
    "manufacturer_rows",
    "metadata_summary",
    "parse_cid",
    "parse_shop_id",
    "parse_shop_ids",
    "price_defaults_view",
    "resolve_account_for",
    "responsible_rows",
    "unsupported_envelope",
    "unsupported_reason",
    "warehouse_rows",
]
