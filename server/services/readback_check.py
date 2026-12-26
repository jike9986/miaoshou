from __future__ import annotations
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_SUBTITLE_FIELDS = ("subTitle", "subtitle", "sellingPoint")
_PRICE_FIELDS = ("price", "priceIncludeVat", "shopPrice", "salePrice")
_ORIGIN_PRICE_FIELDS = ("originPrice", "originPriceIncludeVat", "purchasePrice")
def contains_cjk(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_CJK.search(value))
    if isinstance(value, Mapping):
        return any(contains_cjk(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(contains_cjk(item) for item in value)
    return False
def get_path(source: Any, path: str) -> Any:
    current = source
    for raw in str(path or "").split("."):
        if not raw:
            continue
        name, _, rest = raw.partition("[")
        if name:
            if not isinstance(current, Mapping):
                return None
            current = current.get(name)
        while rest:
            index_text, _, rest = rest.partition("]")
            if not rest and "]" not in index_text:
                pass
            if not str(index_text).strip().isdigit():
                return None
            index = int(index_text)
            if not isinstance(current, (list, tuple)) or index >= len(current):
                return None
            current = current[index]
            rest = rest.lstrip("[")
    return current
def extract_detail_image_urls(notes: Any) -> list[str]:
    if not isinstance(notes, str) or not notes:
        return []
    import html as _html
    urls: list[str] = []
    for match in re.finditer(r"<img\b[^>]*>", notes, re.IGNORECASE):
        tag = match.group(0)
        found = re.search(r"""(?:src)\s*=\s*["']([^"']+)["']""", tag, re.IGNORECASE)
        if found:
            urls.append(_html.unescape(found.group(1)).strip())
    return [url for url in urls if url]
def sku_image_refs(item: Any) -> list[dict[str, str]]:
    properties = item.get("skuPropertyList") if isinstance(item, Mapping) else item
    refs: list[dict[str, str]] = []
    if not isinstance(properties, list):
        return refs
    for prop_index, prop in enumerate(properties):
        if not isinstance(prop, Mapping):
            continue
        for value_index, value in enumerate(prop.get("attrValueList") or []):
            if not isinstance(value, Mapping):
                continue
            url = str(value.get("imgUrl") or value.get("imageUrl")
                      or value.get("image") or "").strip()
            if url:
                refs.append({
                    "path": f"skuPropertyList[{prop_index}].attrValueList[{value_index}]",
                    "url": url,
                })
    return refs
def _same_number(left, right) -> bool:
    def to_float(value):
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value).strip().replace(",", "")
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    a = to_float(left)
    b = to_float(right)
    if a is not None and b is not None:
        return abs(a - b) < 1e-9
    return str(left or "").strip() == str(right or "").strip()
def non_image_data(item: Mapping[str, Any]) -> dict[str, Any]:
    result = deepcopy(dict(item))
    result.pop("imgUrls", None)
    result.pop("notes", None)
    for prop in result.get("skuPropertyList") or []:
        if not isinstance(prop, Mapping):
            continue
        for value in prop.get("attrValueList") or []:
            if isinstance(value, Mapping):
                value.pop("imageUrl", None)
                value.pop("image", None)
    return result
def _attribute_map(attributes: Any) -> dict[str, set[str]] | None:
    if not isinstance(attributes, list):
        return None
    result: dict[str, set[str]] = {}
    for attribute in attributes:
        if not isinstance(attribute, Mapping):
            return None
        attribute_id = str(attribute.get("attributeId") or attribute.get("id") or "").strip()
        if not attribute_id:
            return None
        values = {
            str(value.get("attributeValue") or value.get("value") or "").strip()
            for value in (attribute.get("attributeValues") or [])
            if isinstance(value, Mapping)
        }
        values.discard("")
        result.setdefault(attribute_id, set()).update(values)
    return result
def attributes_match(expected: Any, observed: Any) -> bool:
    expected_map = _attribute_map(expected)
    observed_map = _attribute_map(observed)
    if expected_map is None or observed_map is None:
        return expected == observed
    if set(expected_map) != set(observed_map):
        return False
    return all(expected_map[key] == observed_map[key] for key in expected_map)
def translation_readback_matches(payload: Mapping[str, Any], actual: Mapping[str, Any],
                                 coverage: Mapping[str, Any]) -> bool:
    fields = coverage.get("requestedFields") or {}
    attributes_checked = False
    for path, status in fields.items():
        if status != "translated":
            continue
        if str(path).startswith("skuPropertyList"):
            continue
        if path == "productAttributes" or str(path).startswith("productAttributes["):
            if attributes_checked:
                continue
            attributes_checked = True
            if not attributes_match(payload.get("productAttributes"),
                                    actual.get("productAttributes")):
                return False
            if contains_cjk(actual.get("productAttributes")):
                return False
            continue
        expected = get_path(payload, str(path))
        observed = get_path(actual, str(path))
        if expected != observed or contains_cjk(observed):
            return False
    return True
def _number(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None
def _prices_unchanged(original: Mapping[str, Any], actual: Mapping[str, Any]) -> bool:
    for field in _PRICE_FIELDS:
        if _number(original.get(field)) != _number(actual.get(field)):
            return False
    original_sku = original.get("skuMap") or {}
    actual_sku = actual.get("skuMap") or {}
    if not isinstance(original_sku, Mapping) or not isinstance(actual_sku, Mapping):
        return True
    for key, sku in original_sku.items():
        if not isinstance(sku, Mapping):
            continue
        observed = actual_sku.get(key) or {}
        for field in _PRICE_FIELDS:
            if _number(sku.get(field)) != _number(observed.get(field)):
                return False
    return True
def _prices_match(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> bool:
    for field in _PRICE_FIELDS:
        if _number(expected.get(field)) != _number(actual.get(field)):
            return False
    expected_sku = expected.get("skuMap") or {}
    actual_sku = actual.get("skuMap") or {}
    if not isinstance(expected_sku, Mapping):
        return True
    if expected_sku and not isinstance(actual_sku, Mapping):
        return False
    if not isinstance(actual_sku, Mapping):
        return True
    for key, sku in expected_sku.items():
        if not isinstance(sku, Mapping):
            continue
        observed = actual_sku.get(key)
        if not isinstance(observed, Mapping):
            if any(sku.get(field) not in (None, "") for field in _PRICE_FIELDS):
                return False
            continue
        for field in _PRICE_FIELDS:
            if _number(sku.get(field)) != _number(observed.get(field)):
                return False
    return True
def pricing_preserves_origin_price(original, actual) -> bool:
    from collections import Counter
    for field in _ORIGIN_PRICE_FIELDS:
        if _number(original.get(field)) != _number(actual.get(field)):
            return False
    original_sku = original.get("skuMap") or {}
    actual_sku = actual.get("skuMap") or {}
    if not isinstance(original_sku, Mapping) or not isinstance(actual_sku, Mapping):
        return True
    before = Counter(
        str(_number(v.get("originPrice")))
        for v in original_sku.values() if isinstance(v, Mapping))
    after = Counter(
        str(_number(v.get("originPrice")))
        for v in actual_sku.values() if isinstance(v, Mapping))
    return all(count <= before.get(price, 0) for price, count in after.items())
def _retained_sku_images_unchanged(original: Mapping[str, Any],
                                   actual: Mapping[str, Any]) -> bool:
    return sku_image_refs(original) == sku_image_refs(actual)
def _sku_image_slots_match(original: Mapping[str, Any],
                           actual: Mapping[str, Any],
                           dropped_slots: Iterable[str] | None = None) -> bool:
    before = sku_image_refs(original)
    after = sku_image_refs(actual)
    if not before:
        return True
    def slot_map(item: Mapping[str, Any]) -> dict[str, str]:
        result: dict[str, str] = {}
        props = item.get("skuPropertyList") if isinstance(item, Mapping) else None
        if not isinstance(props, list):
            return result
        for prop in props:
            if not isinstance(prop, Mapping):
                continue
            name = str(prop.get("attrNameCn") or prop.get("attrName")
                       or prop.get("propName") or "").strip()
            for value in (prop.get("attrValueList") or []):
                if not isinstance(value, Mapping):
                    continue
                label = str(value.get("attrValue").strip()
                            if isinstance(value.get("attrValue"), str)
                            else (value.get("attrValue") or "")).strip()
                if not label:
                    continue
                url = str(value.get("imgUrl") or value.get("imageUrl")
                          or value.get("image") or "").strip()
                result[f"{name}|{label}"] = url
        return result
    before_map = slot_map(original)
    after_map = slot_map(actual)
    dropped_set = {str(item) for item in (dropped_slots or ())}
    matched_any = False
    for key, url in before_map.items():
        if not url:
            continue
        if key in after_map:
            matched_any = True
            if key in dropped_set:
                continue
            if not after_map[key]:
                return False
    if matched_any:
        return True
    if len(after) < len(before):
        return False
    return True
def readback_issues(payload: Mapping[str, Any], actual: Mapping[str, Any],
                    original: Mapping[str, Any], coverage: Mapping[str, Any], *,
                    pricing_enabled: bool = False,
                    warehouse_purchase_pricing: bool = False,
                    image_only: bool = False,
                    translate_images: bool = False) -> list[str]:
    comparisons: dict[str, bool] = {}
    comparisons["title"] = actual.get("title") == payload.get("title")
    subtitle_fields = [field for field in _SUBTITLE_FIELDS if field in payload]
    comparisons["subtitle"] = all(
        actual.get(field) == payload.get(field) for field in subtitle_fields)
    comparisons["categoryCid"] = actual.get("cid") == payload.get("cid")
    payload_sku = payload.get("skuMap") or {}
    actual_sku = actual.get("skuMap") or {}
    weight_ok = _same_number(actual.get("weight"), payload.get("weight"))
    if isinstance(payload_sku, Mapping) and isinstance(actual_sku, Mapping):
        for key, sku in payload_sku.items():
            if not isinstance(sku, Mapping):
                continue
            if not _same_number((actual_sku.get(key) or {}).get("weight"),
                                sku.get("weight")):
                weight_ok = False
                break
    comparisons["weight"] = weight_ok
    comparisons["packageDimensions"] = all(
        actual.get(field) == payload.get(field)
        for field in ("packageLength", "packageWidth", "packageHeight"))
    comparisons["sizeChart"] = actual.get("sizeChart") == payload.get("sizeChart")
    comparisons["mainImages"] = actual.get("imgUrls") == payload.get("imgUrls")
    comparisons["detailImages"] = (
        extract_detail_image_urls(actual.get("notes"))
        == extract_detail_image_urls(payload.get("notes")))
    comparisons["skuImages"] = True
    if pricing_enabled:
        comparisons["prices"] = _prices_match(payload, actual)
        comparisons["originPriceUnchanged"] = pricing_preserves_origin_price(original, actual)
    elif warehouse_purchase_pricing:
        comparisons["prices"] = _prices_match(payload, actual)
        comparisons["originPriceUnchanged"] = pricing_preserves_origin_price(original, actual)
    elif payload.get("_costFloorAdjustments"):
        comparisons["prices"] = _prices_match(payload, actual)
    else:
        comparisons["prices"] = _prices_unchanged(original, actual)
    comparisons["translations"] = (translation_readback_matches(payload, actual, coverage)
                                   if coverage else True)
    if image_only:
        comparisons["nonImageFields"] = (
            non_image_data(original) == non_image_data(actual))
    if translate_images:
        from services import pre_save_check
        comparisons["detailImagesOnly"] = (
            actual.get("notes", "") == pre_save_check.detail_images_only(
                extract_detail_image_urls(payload.get("notes"))))
    return [name for name, passed in comparisons.items() if not passed]
def details(payload: Mapping[str, Any], actual: Mapping[str, Any],
            original: Mapping[str, Any], coverage: Mapping[str, Any], *,
            pricing_enabled: bool = False,
            warehouse_purchase_pricing: bool = False,
            image_only: bool = False,
            translate_images: bool = False) -> list[dict[str, Any]]:
    failed = set(readback_issues(
        payload, actual, original, coverage,
        pricing_enabled=pricing_enabled, image_only=image_only,
        translate_images=translate_images))
    checked: Iterable[str] = (
        "title", "subtitle", "categoryCid", "weight", "packageDimensions", "sizeChart",
        "mainImages", "detailImages", "prices", "translations",
    )
    rows = [{"field": name, "status": "failed" if name in failed else "passed"}
            for name in checked]
    if pricing_enabled:
        rows.append({"field": "originPriceUnchanged",
                     "status": "failed" if "originPriceUnchanged" in failed else "passed"})
    if image_only:
        rows.append({"field": "nonImageFields",
                     "status": "failed" if "nonImageFields" in failed else "passed"})
    if translate_images:
        rows.append({"field": "detailImagesOnly",
                     "status": "failed" if "detailImagesOnly" in failed else "passed"})
    return rows
