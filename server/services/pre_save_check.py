from __future__ import annotations
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any
_DETAIL_HARD_LIMIT = 30
_IMG_TAG = re.compile(r"<img\b[^>]*>", flags=re.IGNORECASE)
_IMG_SRC = re.compile(r"""src\s*=\s*["']?([^"'\s>]+)""", flags=re.IGNORECASE)
class _DetailImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: list[str] = []
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "img":
            return
        for name, value in attrs:
            if name.lower() == "src" and value:
                url = value.strip()
                if url.startswith(("http://", "https://")):
                    self.urls.append(url)
                break
def extract_detail_image_urls(notes: Any) -> list[str]:
    if not isinstance(notes, str) or not notes:
        return []
    parser = _DetailImageParser()
    try:
        parser.feed(notes)
        parser.close()
    except Exception:  # noqa: BLE001 - 残缺 HTML 不该炸掉整次入仓
        pass
    found: list[str] = list(parser.urls)
    for match in _IMG_SRC.finditer(notes):
        url = (match.group(1) or "").strip()
        if url.startswith(("http://", "https://")) and url not in found:
            found.append(url)
    return found
def detail_images_only(urls: Iterable[str]) -> str:
    from html import escape
    return "".join(f'<img src="{escape(url, quote=True)}">' for url in urls)
def normalize_detail_html(notes: Any) -> str:
    return detail_images_only(extract_detail_image_urls(notes))
def _is_price_field(key: Any) -> bool:
    return "price" in str(key).casefold()
def _price_fields(value: Any, path: str = "") -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if isinstance(value, Mapping):
        for key, nested in value.items():
            child = f"{path}.{key}" if path else str(key)
            if _is_price_field(key):
                fields[child] = deepcopy(nested)
            else:
                fields.update(_price_fields(nested, child))
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            fields.update(_price_fields(nested, f"{path}[{index}]"))
    return fields
def prices_unchanged(original: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    before = _price_fields(original)
    after = _price_fields(payload)
    sku_map = payload.get("skuMap") or {}
    for path, value in before.items():
        if path.startswith("skuMap."):
            sku_key = path.split(".", 2)[1]
            if sku_key not in sku_map:
                continue
        if path not in after or after[path] != value:
            return False
    for path in after.keys() - before.keys():
        if path.startswith("skuMap."):
            sku_key = path.split(".", 2)[1]
            if sku_key not in (original.get("skuMap") or {}):
                continue
        return False
    return True
def _decimal_or_none(value: Any) -> Any:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return value
def pricing_preserves_origin_price(original, payload) -> bool:
    before = original.get("skuMap") or {}
    after = payload.get("skuMap") or {}
    from collections import Counter
    before_prices = Counter(
        str(_decimal_or_none(v.get("originPrice")))
        for v in before.values() if isinstance(v, Mapping))
    after_prices = Counter(
        str(_decimal_or_none(v.get("originPrice")))
        for v in after.values() if isinstance(v, Mapping))
    if all(count <= before_prices.get(price, 0)
           for price, count in after_prices.items()):
        return True
    for key, sku in before.items():
        if not isinstance(sku, Mapping):
            continue
        source = sku.get("originPrice")
        if key not in after:
            if str(sku.get("isDelete", "0")) != "1":
                return False
            continue
        target = after.get(key)
        if not isinstance(target, Mapping):
            return False
        if source in (None, "") and target.get("originPrice") in (None, ""):
            continue
        if _decimal_or_none(source) != _decimal_or_none(target.get("originPrice")):
            return False
    before_prices = sorted(
        str(_decimal_or_none(v.get("originPrice")))
        for v in before.values() if isinstance(v, Mapping))
    after_prices = sorted(
        str(_decimal_or_none(v.get("originPrice")))
        for v in after.values() if isinstance(v, Mapping))
    return before_prices == after_prices
def _ci(payload: Mapping[str, Any], key: str) -> Any:
    if key in payload:
        return payload.get(key)
    lowered = key.casefold()
    for name, value in payload.items():
        if str(name).casefold() == lowered:
            return value
    return None
def pre_save_issues(
    original: Mapping[str, Any],
    payload: Mapping[str, Any],
    coverage: Mapping[str, Any] | None,
    *,
    main_limit: int = 9,
    detail_limit: int = 30,
    package_dimensions: Mapping[str, Any] | None = None,
    size_chart_url: str = "",
    process_images_enabled: bool = True,
    image_only: bool = False,
    pricing_enabled: bool = False,
    warehouse_purchase_pricing: bool = False,
    title_review_words: Iterable[str] | None = None,
    image_review_pending: Any = None,
    requirements: Mapping[str, Any] | None = None,
) -> list[str]:
    issues: list[str] = []
    coverage = coverage or {}
    if coverage and (coverage.get("complete") is not True
                     or coverage.get("missingFields")):
        issues.append("translation coverage is incomplete")
    cid = str(_ci(payload, "cid") or "").strip()
    if not cid.isdigit() or int(cid) <= 0:
        issues.append("category cid is missing")
    if image_only:
        for key in ("packageLength", "packageWidth", "packageHeight"):
            value = _ci(payload, key)
            if value in (None, ""):
                issues.append("existing package dimensions are invalid")
                break
        if _non_image_data(original) != _non_image_data(payload):
            issues.append("non-image fields changed during image-only processing")
    else:
        expected = package_dimensions or {}
        if expected:
            for key, want in expected.items():
                if _ci(payload, key) != want:
                    issues.append("package dimensions do not match the selected settings")
                    break
        if size_chart_url and _ci(payload, "sizeChart") != size_chart_url:
            issues.append("selected size chart is missing")
    main_images = _ci(payload, "imgUrls")
    if not isinstance(main_images, list) or not main_images:
        issues.append("at least one main image is required")
    elif process_images_enabled and len(main_images) > main_limit:
        issues.append("main image count exceeds its configured limit")
    detail_urls = extract_detail_image_urls(_ci(payload, "notes"))
    if len(detail_urls) > _DETAIL_HARD_LIMIT:
        issues.append(
            f"detail image count {len(detail_urls)} exceeds the platform limit "
            f"of {_DETAIL_HARD_LIMIT}")
    if process_images_enabled:
        if len(detail_urls) > detail_limit:
            issues.append("detail image count exceeds its configured limit")
        if _ci(payload, "notes") not in (None, "") and \
                _ci(payload, "notes") != detail_images_only(detail_urls):
            issues.append("detail contains text or non-image layout")
    else:
        original_main = _ci(original, "imgUrls")
        original_detail = extract_detail_image_urls(_ci(original, "notes"))
        if (main_images != original_main
                or detail_urls != original_detail
                or not _retained_sku_images_unchanged(original, payload)):
            issues.append("image fields changed while image processing is disabled")
    if not prices_unchanged(original, payload):
        if warehouse_purchase_pricing:
            if not pricing_preserves_origin_price(original, payload):
                issues.append("pricing must not change any SKU originPrice")
        elif not pricing_enabled:
            issues.append("one or more price fields changed")
        elif not pricing_preserves_origin_price(original, payload):
            issues.append("pricing must not change any SKU originPrice")
    if requirements is not None:
        from services.category_service import validate_requirements
        issues.extend(validate_requirements(payload, requirements))
    if title_review_words is not None:
        words = [str(word) for word in title_review_words if str(word)]
        if words:
            issues.append("title contains words that require review: "
                          + ", ".join(words))
    if image_review_pending is not None:
        gate = image_review_pending if isinstance(image_review_pending, Mapping) else {}
        if gate.get("blocked"):
            message = str(gate.get("message") or "main image classification needs review")
            issues.append(f"main image classification needs review: {message}")
    return issues
def _retained_sku_images_unchanged(original: Mapping[str, Any],
                                   payload: Mapping[str, Any]) -> bool:
    before_props = original.get("skuPropertyList") or []
    after_props = payload.get("skuPropertyList") or []
    if not isinstance(before_props, list) or not isinstance(after_props, list):
        return False
    if len(before_props) != len(after_props):
        return False
    for before_prop, after_prop in zip(before_props, after_props, strict=True):
        if not isinstance(before_prop, Mapping) or not isinstance(after_prop, Mapping):
            return False
        before_values = before_prop.get("attrValueList") or []
        after_values = after_prop.get("attrValueList") or []
        if not isinstance(before_values, list) or not isinstance(after_values, list):
            return False
        before_ids = [v.get("attrValueId") for v in before_values if isinstance(v, Mapping)]
        after_ids = [v.get("attrValueId") for v in after_values if isinstance(v, Mapping)]
        if len(before_ids) != len(before_values) or len(after_ids) != len(after_values):
            return False
        if (len(after_values) < len(before_values)
                and str(before_prop.get("attrName", "")).casefold()
                not in {"颜色", "色彩", "color", "colour", "warna"}):
            return False
        if (all(v not in (None, "") for v in before_ids + after_ids)
                and len(set(before_ids)) == len(before_ids)):
            retained = set(after_ids)
            if len(retained) != len(after_ids):
                return False
            if after_ids != [v for v in before_ids if v in retained]:
                return False
            before_by_id = dict(zip(before_ids, before_values, strict=True))
            pairs = [(before_by_id[v], after_v)
                     for v, after_v in zip(after_ids, after_values, strict=True)]
        else:
            if len(before_values) != len(after_values):
                return False
            pairs = list(zip(before_values, after_values, strict=True))
        for before_value, after_value in pairs:
            if not isinstance(before_value, Mapping) or not isinstance(after_value, Mapping):
                return False
            for field in ("imgUrl", "supplementarySkuImageUrls"):
                if before_value.get(field) != after_value.get(field):
                    return False
    return True
_IMAGE_KEYS = {"imgurls", "notes", "sizechart"}
def _non_image_data(payload: Mapping[str, Any]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for key, value in (payload or {}).items():
        lowered = str(key).casefold()
        if lowered in _IMAGE_KEYS:
            continue
        if lowered == "skupropertylist" and isinstance(value, list):
            snapshot[key] = _strip_sku_images(value)
            continue
        snapshot[key] = value
    return snapshot
def _strip_sku_images(props: list[Any]) -> list[Any]:
    cleaned: list[Any] = []
    for prop in props:
        if not isinstance(prop, Mapping):
            cleaned.append(prop)
            continue
        body = {}
        for key, value in prop.items():
            if _IMG_TAG.search(str(key)) or str(key).casefold() in {"imgurl", "img", "image"}:
                continue
            if isinstance(value, str) and _IMG_SRC.search(value):
                body[key] = _IMG_SRC.sub("", value)
            else:
                body[key] = value
        cleaned.append(body)
    return cleaned
