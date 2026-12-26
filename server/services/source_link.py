from __future__ import annotations
import logging
import re
import time
from collections.abc import Iterable, Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import urlsplit
logger = logging.getLogger("aohuang.source_link")
OFFER_URL_TEMPLATE = "https://detail.1688.com/offer/{offer}.html"
_SOURCE_1688 = {"1688", "1688.com", "1688cn", "alibaba1688", "alibaba"}
_OFFER_ID_RE = re.compile(r"^\d{6,16}$")
_URL_OFFER_RE = re.compile(r"/offer/(\d{6,16})(?:\.html|/|$)", re.IGNORECASE)
_QUERY_OFFER_RE = re.compile(r"[?&](?:offerId|offer_id|id)=(\d{6,16})", re.IGNORECASE)
def is_1688_source(value: Any) -> bool:
    return str(value or "").strip().lower() in _SOURCE_1688
def extract_offer_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if _OFFER_ID_RE.match(text):
        return text
    for pattern in (_URL_OFFER_RE, _QUERY_OFFER_RE):
        found = pattern.search(text)
        if found:
            return found.group(1)
    head = text.split(".", 1)[0]
    if _OFFER_ID_RE.match(head):
        return head
    return ""
def normalize_source_url(value: Any) -> str:
    offer = extract_offer_id(value)
    if offer:
        return OFFER_URL_TEMPLATE.format(offer=offer)
    text = str(value or "").strip()
    if text.startswith("https://") or text.startswith("http://"):
        return text
    return ""
def _is_1688_host(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "1688.com" or host.endswith(".1688.com")
def capture_from_box_row(row: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    title = str(row.get("title") or "").strip()
    for source in (row.get("sourceList") or []):
        if not isinstance(source, Mapping):
            continue
        if not is_1688_source(source.get("source")):
            continue
        raw = (source.get("sourceItemUrl") or source.get("sourceUrl")
               or source.get("url") or source.get("sourceItemId") or "")
        offer = extract_offer_id(raw)
        url = normalize_source_url(raw)
        if not url:
            continue
        captured: dict[str, Any] = {
            "sourceUrl": url,
            "sourceCapturedAt": time.time(),
        }
        if offer:
            captured["sourceItemId"] = offer
        if title:
            captured["sourceTitle"] = title
        return captured
    return {}
def capture_from_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    for source in (payload.get("sourceList") or []):
        if not isinstance(source, Mapping):
            continue
        if not is_1688_source(source.get("source")):
            continue
        raw = (source.get("sourceItemId") or source.get("sourceUrl")
               or source.get("url") or "")
        url = normalize_source_url(raw)
        if url:
            return {"sourceUrl": url,
                    **({"sourceItemId": extract_offer_id(raw)}
                       if extract_offer_id(raw) else {})}
    for key in ("sourceItemId", "oriItemId", "sourceUrl"):
        raw = str(payload.get(key) or "").strip()
        if not raw:
            continue
        url = normalize_source_url(raw)
        if url:
            return {"sourceUrl": url,
                    **({"sourceItemId": extract_offer_id(raw)}
                       if extract_offer_id(raw) else {})}
    return {}
def attach_source(payload: dict[str, Any], source: Mapping[str, Any]) -> bool:
    if not isinstance(payload, dict) or not source:
        return False
    changed = False
    for key, value in source.items():
        if not value:
            continue
        if payload.get(key):
            continue
        payload[key] = value
        changed = True
    return changed
def capture_from_common_box(client: Any, common_detail_id: Any) -> dict[str, Any]:
    if client is None or not common_detail_id:
        return {}
    try:
        response = client.common_box_detail(common_detail_id)
    except Exception:  # noqa: BLE001
        return {}
    data = (response or {}).get("data") or {}
    edit = data.get("editCommonCollectBoxDetail") or {}
    if not isinstance(edit, Mapping):
        return {}
    captured = capture_from_box_row(edit)
    if captured:
        original = str(edit.get("title") or "").strip()
        if original:
            captured.setdefault("sourceTitle", original)
    return captured
def source_url_of(payload: Mapping[str, Any] | None) -> str:
    if not isinstance(payload, Mapping):
        return ""
    text = str(payload.get("sourceUrl") or "").strip()
    if text:
        return text
    return normalize_source_url(payload.get("sourceItemId"))
def source_urls_of(payloads: Iterable[Mapping[str, Any] | None]) -> list[str]:
    seen: list[str] = []
    for payload in payloads:
        url = source_url_of(payload)
        if url and url not in seen:
            seen.append(url)
    return seen
COMMON_BOX_STOCK_CAP = 99999
COMMON_BOX_ATTR_VALUE_MAX = 255
COMMON_BOX_IMAGE_MAX = 15
COMMON_BOX_WEIGHT_DECIMALS = 2
_NOTES_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
def _clamp_image_urls(edit: dict[str, Any]) -> int:
    urls = edit.get("imgUrls")
    if not isinstance(urls, list) or len(urls) <= COMMON_BOX_IMAGE_MAX:
        return 0
    dropped = len(urls) - COMMON_BOX_IMAGE_MAX
    edit["imgUrls"] = urls[:COMMON_BOX_IMAGE_MAX]
    return dropped
def _clamp_notes_images(edit: dict[str, Any]) -> int:
    notes = edit.get("notes")
    if not isinstance(notes, str) or not notes:
        return 0
    tags = list(_NOTES_IMG_TAG.finditer(notes))
    if len(tags) <= COMMON_BOX_IMAGE_MAX:
        return 0
    dropped = len(tags) - COMMON_BOX_IMAGE_MAX
    for match in reversed(tags[COMMON_BOX_IMAGE_MAX:]):
        notes = notes[:match.start()] + notes[match.end():]
    edit["notes"] = notes
    return dropped
def _clamp_weight(edit: dict[str, Any]) -> bool:
    weight = edit.get("weight")
    if not isinstance(weight, (int, float)) or isinstance(weight, bool):
        return False
    raw = Decimal(str(weight))
    quantum = Decimal(1).scaleb(-COMMON_BOX_WEIGHT_DECIMALS)
    rounded = raw.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded == raw:
        return False
    edit["weight"] = float(rounded)
    return True
def sanitize_common_box_edit(edit: dict[str, Any], *,
                             common_detail_id: Any = None) -> dict[str, int]:
    stats = {
        "imgUrls": _clamp_image_urls(edit),
        "notes": _clamp_notes_images(edit),
        "attrs": _clamp_attr_values(edit),
        "weight": 1 if _clamp_weight(edit) else 0,
    }
    if any(stats.values()):
        logger.warning(
            "公共箱 %s 载体字段超限已收敛：imgUrls砍%d张 notes砍%d张 "
            "超长规格%d处 weight修正%d处",
            common_detail_id, stats["imgUrls"], stats["notes"],
            stats["attrs"], stats["weight"])
    return stats
def _clamp_attr_values(edit: dict[str, Any]) -> int:
    clamped = 0
    def _fix(value: Any) -> Any:
        nonlocal clamped
        if isinstance(value, str) and len(value) > COMMON_BOX_ATTR_VALUE_MAX:
            clamped += 1
            return value[:COMMON_BOX_ATTR_VALUE_MAX]
        return value
    for attr in edit.get("sourceAttrs") or []:
        if isinstance(attr, dict) and "value" in attr:
            attr["value"] = _fix(attr["value"])
    for entry in (edit.get("skuMap") or {}).values():
        if not isinstance(entry, dict):
            continue
        for key, value in list(entry.items()):
            if isinstance(value, str):
                entry[key] = _fix(value)
        for attr in entry.get("attrs") or []:
            if isinstance(attr, dict) and "value" in attr:
                attr["value"] = _fix(attr["value"])
    return clamped
def build_source_list(url: str) -> list[dict[str, Any]]:
    normalized = normalize_source_url(url)
    if not normalized:
        return []
    offer = extract_offer_id(normalized)
    entry: dict[str, Any] = {
        "remark": None,
        "source": "1688",
        "sourceSite": "",
        "sourceItemUrl": normalized,
    }
    if offer:
        entry["sourceItemId"] = offer
    return [entry]
def override_common_box_source(client: Any, common_detail_id: int | str,
                               url: str, *,
                               cache: dict[str, Any] | None = None) -> dict[str, Any]:
    from copy import deepcopy
    from services.miaoshou import MiaoshouError
    fresh = cache if cache is not None else {}
    wanted = normalize_source_url(url)
    if not wanted:
        return {"ok": False, "changed": False, "error": "货源链接无法识别"}
    if not str(common_detail_id).isdigit():
        return {"ok": False, "changed": False, "error": "公共箱 detailId 不合法"}
    if "edit" not in fresh or int(fresh.get("cid") or 0) != int(common_detail_id):
        try:
            detail = client.common_box_detail(int(common_detail_id))
        except MiaoshouError as exc:
            return {"ok": False, "changed": False, "error": f"读取公共箱失败：{exc}"}
        block = detail.get("data") or {}
        edit = block.get("editCommonCollectBoxDetail") or {}
        oss_md5 = block.get("ossMd5")
        if not isinstance(edit, dict) or not edit:
            return {"ok": False, "changed": False, "error": "公共箱详情缺少编辑结构"}
        if not oss_md5:
            return {"ok": False, "changed": False, "error": "公共箱详情缺少 ossMd5"}
        template = deepcopy(edit)
        if isinstance(template.get("stock"), (int, float)) \
                and template["stock"] > COMMON_BOX_STOCK_CAP:
            template["stock"] = COMMON_BOX_STOCK_CAP
        for entry in (template.get("skuMap") or {}).values():
            if isinstance(entry, dict):
                stock = entry.get("stock")
                if isinstance(stock, (int, float)) and stock > COMMON_BOX_STOCK_CAP:
                    entry["stock"] = COMMON_BOX_STOCK_CAP
        sanitize_common_box_edit(template, common_detail_id=common_detail_id)
        fresh["cid"] = int(common_detail_id)
        fresh["edit"] = template
        fresh["oss"] = oss_md5
    edit = fresh["edit"]
    oss_md5 = fresh["oss"]
    before_list = edit.get("sourceList") or []
    before = ""
    if before_list and isinstance(before_list[0], Mapping):
        before = str(before_list[0].get("sourceItemUrl")
                     or before_list[0].get("sourceItemId") or "")
    before_offer = extract_offer_id(before)
    wanted_offer = extract_offer_id(wanted)
    if before_offer and wanted_offer and before_offer == wanted_offer:
        return {"ok": True, "changed": False, "before": before, "after": wanted}
    body_edit = deepcopy(edit)
    body_edit["sourceList"] = build_source_list(wanted)
    if isinstance(body_edit.get("sourceMataInfo"), dict) and wanted_offer:
        body_edit["sourceMataInfo"]["oriItemNum"] = wanted_offer
    sanitize_common_box_edit(body_edit, common_detail_id=common_detail_id)
    try:
        response = client.edit_common_box_detail({
            "commonCollectBoxDetailId": int(common_detail_id),
            "ossMd5": oss_md5,
            "editCommonCollectBoxDetail": body_edit,
        })
    except MiaoshouError as exc:
        fresh.pop("edit", None)
        fresh.pop("oss", None)
        return {"ok": False, "changed": False, "before": before,
                "error": f"写入货源链接失败：{exc}"}
    returned_oss = (response.get("data") or {}).get("ossMd5") \
        if isinstance(response, dict) else None
    if returned_oss:
        fresh["oss"] = returned_oss
    else:
        fresh.pop("edit", None)
        fresh.pop("oss", None)
    fresh["edit"] = body_edit
    if cache is not None:
        return {"ok": True, "changed": True, "before": before, "after": wanted,
                "verified": False}
    try:
        verify = client.common_box_detail(int(common_detail_id))
        verified = ((verify.get("data") or {})
                    .get("editCommonCollectBoxDetail") or {}).get("sourceList") or []
        after = ""
        if verified and isinstance(verified[0], Mapping):
            after = str(verified[0].get("sourceItemUrl")
                        or verified[0].get("sourceItemId") or "")
        after_offer = extract_offer_id(after)
        if wanted_offer and after_offer != wanted_offer:
            return {"ok": False, "changed": False, "before": before,
                    "after": after, "error": "回读校验不符，上游没有接受该链接"}
        return {"ok": True, "changed": True, "before": before, "after": after}
    except MiaoshouError as exc:
        return {"ok": True, "changed": True, "before": before,
                "after": wanted, "verified": False,
                "error": f"已写入但回读失败：{exc}"}
_TITLE_PATTERNS = (
    re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL),
    re.compile(r'"subject":"(.*?)"'),
    re.compile(r'name="description"\s+content="(.*?)"', re.IGNORECASE),
)
STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_MALFORMED = "malformed"
STATUS_DEAD = "dead"
STATUS_VERIFIED = "verified"
STATUS_UNKNOWN = "unknown"
def _clean_title(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", str(raw or ""))
    return re.sub(r"\s+", " ", text).strip()[:160]
def verify_offer_live(url: str, *, client: Any = None,
                      timeout: float = 12.0) -> dict[str, Any]:
    normalized = normalize_source_url(url)
    offer = extract_offer_id(normalized or url)
    if not offer:
        return {"status": STATUS_MALFORMED, "offerId": "", "httpStatus": 0,
                "title": "", "error": "无法从链接里识别 1688 offer id"}
    if client is None:
        return {"status": STATUS_UNKNOWN, "offerId": offer, "httpStatus": 0,
                "title": "", "error": "没有可用账号，无法联网校验"}
    from services.miaoshou import MiaoshouError
    try:
        listing = client.common_box_list(page_no=1, page_size=5,
                                         source_item_keyword=offer)
    except MiaoshouError as exc:
        return {"status": STATUS_UNKNOWN, "offerId": offer, "httpStatus": 0,
                "title": "", "error": f"查询失败：{exc}"}
    except Exception as exc:  # noqa: BLE001 - 网络/上游异常都算「无法确认」
        return {"status": STATUS_UNKNOWN, "offerId": offer, "httpStatus": 0,
                "title": "", "error": f"{type(exc).__name__}: {exc}"[:160]}
    rows = (listing.get("data") or {}).get("detailList") or []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        for source in (row.get("sourceList") or []):
            if not isinstance(source, Mapping):
                continue
            if extract_offer_id(source.get("sourceItemId")
                                or source.get("sourceItemUrl")) == offer:
                return {"status": STATUS_VERIFIED, "offerId": offer,
                        "httpStatus": 200,
                        "title": _clean_title(str(row.get("title") or "")),
                        "error": ""}
    return {"status": STATUS_UNKNOWN, "offerId": offer, "httpStatus": 0,
            "title": "", "error": "妙手采集箱里没有该货源，无法确认（不代表失效）"}
def check_payload_source(payload: Mapping[str, Any] | None, *, client: Any = None,
                         timeout: float = 12.0) -> dict[str, Any]:
    url = source_url_of(payload)
    if not url:
        return {"status": STATUS_MISSING, "url": "", "offerId": "",
                "httpStatus": 0, "title": "", "error": "未记录货源链接"}
    offer = extract_offer_id(url)
    if not offer:
        return {"status": STATUS_MALFORMED, "url": url, "offerId": "",
                "httpStatus": 0, "title": "", "error": "链接里没有 1688 offer id"}
    result: dict[str, Any] = {"status": STATUS_OK, "url": url, "offerId": offer,
                              "httpStatus": 0, "title": "", "error": ""}
    if client is not None:
        checked = verify_offer_live(url, client=client, timeout=timeout)
        result.update(checked)
        result["url"] = url
    return result
