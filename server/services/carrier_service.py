from __future__ import annotations  # noqa: I001
import logging
import hashlib
import queue
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit
from sqlalchemy.orm import Session
from core import errors
from core.constants import (
    CARRIER_ITEM_RETRY_PAUSE_SECONDS,
    CARRIER_ITEM_RETRY_ROUNDS,
    GATEWAY_COOLDOWN_MAX_SECONDS,
)
from services import setting_service
from services import source_link
from services.miaoshou import MiaoshouClient, MiaoshouError
logger = logging.getLogger("aohuang.carrier")
def _norm(text: Any) -> str:
    return str(text or "").strip().casefold().replace(" ", "")
_COLOR_WORDS: frozenset[str] = frozenset({"颜色", "色彩", "color", "colour", "warna"})
_SIZE_WORDS: frozenset[str] = frozenset({"尺码", "尺寸", "size", "saiz", "ukuran"})
def _kind(value: Any) -> str:
    text = _norm(value)
    if text in _COLOR_WORDS:
        return "color"
    if text in _SIZE_WORDS:
        return "size"
    return ""
_COST_FLOOR_VALUE = re.compile(
    r"基础成本[^0-9]{0,24}([0-9]+(?:\.[0-9]+)?)\s*[A-Z]{3}", re.IGNORECASE)
MAX_COST_FLOOR_RETRIES = 12
CLAIM_PRICE_BUMP = Decimal("1.18")
MAX_VERSION_REFRESH = 5
_SIZE_PATTERN = re.compile(
    r"^\s*\d{1,3}(?:\s*[-–~]\s*\d{1,3})?\s*$|"
    r"^\s*(?:XXS|XS|S|M|L|XL|XXL|XXXL|2XL|3XL|4XL|FREE|F)\s*$",
    re.I)
SEASON_VALUE_IDS = {
    "musim bunga": "1001161",
    "musim panas": "1001162",
    "musim luruh": "1003131",
    "musim sejuk": "1001163",
    "semua musim": "1005840",
}
_SEASON_NAME_CN = {
    "春季": "musim bunga", "春天": "musim bunga",
    "夏季": "musim panas", "夏天": "musim panas",
    "秋季": "musim luruh", "秋天": "musim luruh",
    "冬季": "musim sejuk", "冬天": "musim sejuk",
    "四季": "semua musim", "全季节": "semua musim", "全年": "semua musim",
}
def season_option_id(name: Any) -> str:
    text = str(name or "").strip().casefold()
    if not text:
        return ""
    if text in SEASON_VALUE_IDS:
        return SEASON_VALUE_IDS[text]
    mapped_cn = _SEASON_NAME_CN.get(text)
    if mapped_cn:
        return SEASON_VALUE_IDS[mapped_cn]
    import difflib
    close = difflib.get_close_matches(text, list(SEASON_VALUE_IDS), n=1, cutoff=0.72)
    return SEASON_VALUE_IDS[close[0]] if close else ""
def normalize_season_attributes(payload: Any) -> int:
    fixed = 0
    if not isinstance(payload, dict):
        return 0
    for attribute in payload.get("productAttributes") or []:
        if (not isinstance(attribute, dict)
                or str(attribute.get("attributeId") or "") != "100397"):
            continue
        for value in attribute.get("attributeValues") or []:
            if not isinstance(value, dict) or value.get("valueId") not in (None, ""):
                continue
            option_id = season_option_id(value.get("valueName"))
            if option_id:
                value["valueId"] = option_id
                fixed += 1
    return fixed
def _claim_site_rate(site: str) -> Decimal | None:
    from services import exchange_rate
    currency = exchange_rate.currency_for_site(site) if site else "MYR"
    rate, _source = exchange_rate.cached_rate(currency=currency)
    if rate is None:
        rate, _source = exchange_rate.live_rate(currency=currency)
    if rate is None:
        rate = exchange_rate.fallback_rate(currency)
    if rate is None:
        return None
    try:
        value = Decimal(str(rate))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if value > 0 else None
def _raise_price_to_reported_floor(payload: Mapping[str, Any], exc: MiaoshouError
                                   ) -> dict[str, Any] | None:
    message = str((exc.payload or {}).get("message")
                  or (exc.payload or {}).get("msg") or exc)
    if "无法覆盖产品基础成本" not in message:
        return None
    floor: Decimal | None = None
    floor_match = _COST_FLOOR_VALUE.search(message)
    if floor_match is not None:
        try:
            floor = Decimal(str(floor_match.group(1)))
        except InvalidOperation:
            floor = None
    sku_map = payload.get("skuMap")
    if not isinstance(sku_map, dict):
        return None
    site = str(payload.get("site") or "").strip().upper()
    rate = _claim_site_rate(site)
    changed: list[str] = []
    old_price: Decimal | None = None
    new_price: Decimal | None = None
    used_floor = False
    for key, sku in sku_map.items():
        if not isinstance(sku, dict) or str(sku.get("isDelete", "0")) == "1":
            continue
        try:
            current = Decimal(str(sku.get("price")))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if current <= 0:
            continue
        purchase = sku.get("originPrice")
        purchase_d: Decimal | None = None
        if purchase not in (None, ""):
            try:
                candidate = Decimal(str(purchase))
                if candidate > 0:
                    purchase_d = candidate
            except (InvalidOperation, TypeError, ValueError):
                purchase_d = None
        if purchase_d is None and rate is not None and rate > 0:
            try:
                purchase_d = current * rate
            except (InvalidOperation, TypeError, ValueError):
                purchase_d = None
            if purchase_d is not None and purchase_d <= 0:
                purchase_d = None
        if purchase_d is None:
            if floor is None:
                continue
            target = (floor + Decimal("0.01")).quantize(Decimal("0.01"))
            if target <= current:
                continue
            if old_price is None:
                old_price = current
                new_price = target
            sku["price"] = format(target, ".2f")
            sku["priceIncludeVat"] = format(target, ".2f")
            changed.append(str(key))
            used_floor = True
            continue
        quoted_cny = (purchase_d * CLAIM_PRICE_BUMP).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP)
        if rate is not None and rate > 0:
            target = (quoted_cny / rate).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            target = (current * (quoted_cny / purchase_d)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
        if floor is not None and target < floor:
            target = (floor + Decimal("0.01")).quantize(Decimal("0.01"))
            used_floor = True
        if target <= current:
            continue
        if old_price is None:
            old_price = current
            new_price = target
        sku["price"] = format(target, ".2f")
        sku["priceIncludeVat"] = format(target, ".2f")
        changed.append(str(key))
    if not changed:
        return None
    return {"oldPrice": format(old_price or 0, ".2f"),
            "newPrice": format(new_price or 0, ".2f"),
            "costFloor": format(floor, ".2f") if floor is not None else None,
            "bumpRatio": str(CLAIM_PRICE_BUMP),
            "usedFloor": used_floor,
            "skuKeys": changed}
LINK_POOL_KEY = "carrier.links"
SKU_ITEM_NUM_MAX = 50
POOL_SIZE = 5
MAX_FAILURES = 2
OFFER_URL_TEMPLATE = "https://detail.1688.com/offer/{offer}.html"
COLLECT_SETTLE_SECONDS = 3.0
COLLECT_SETTLE_ROUNDS = 12
COLLECT_TOTAL_BUDGET_SECONDS = 360.0
COLLECT_PER_LINK_BUDGET_SECONDS = 90.0
class CarrierError(errors.AppError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(errors.CARRIER_UNAVAILABLE, message, status=422, details=details)
class CarrierPaused(Exception):
    pass
def _pool(db: Session) -> dict[str, Any]:
    value = setting_service.get(db, LINK_POOL_KEY) or {}
    return value if isinstance(value, dict) else {}
def list_links(db: Session) -> dict[str, Any]:
    return _pool(db)
def offer_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith(("http://", "https://")):
        return text
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) < 6:
        return ""
    return OFFER_URL_TEMPLATE.format(offer=digits)
def add_links(db: Session, urls: Iterable[str]) -> int:
    pool = _pool(db)
    links = pool.get("links") if isinstance(pool.get("links"), list) else []
    known = {str(item.get("url")) for item in links if isinstance(item, Mapping)}
    added = 0
    for url in urls:
        if len(links) >= POOL_SIZE:
            break
        raw = str(url or "").strip()
        if not raw:
            continue
        text = raw if raw.startswith(("http://", "https://")) else offer_url(raw)
        if not text or text in known:
            continue
        if not valid_source_link(text):
            continue
        links.append({"url": text, "addedAt": time.time(), "failed": 0, "ok": 0,
                      "usedAt": None})
        known.add(text)
        added += 1
    pool["links"] = links
    setting_service.put_isolated(LINK_POOL_KEY, pool, db=db)
    return added
def valid_source_link(url: str) -> bool:
    parts = urlsplit(str(url or "").strip())
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower()
    if not (host == "1688.com" or host.endswith(".1688.com")):
        return False
    return bool(offer_id(url))
def remove_links(db: Session, urls: Iterable[str]) -> int:
    wanted = {str(url or "").strip() for url in urls}
    pool = _pool(db)
    links = pool.get("links") if isinstance(pool.get("links"), list) else []
    kept = [item for item in links
            if not (isinstance(item, Mapping) and str(item.get("url")) in wanted)]
    removed = len(links) - len(kept)
    pool["links"] = kept
    setting_service.put_isolated(LINK_POOL_KEY, pool, db=db)
    return removed
def offer_id(url: str) -> str:
    path = urlsplit(str(url or "")).path
    for part in path.replace(".html", "").split("/"):
        if part.isdigit() and len(part) >= 6:
            return part
    return ""
def harvest_from_payloads(db: Session, payloads: Iterable[Mapping[str, Any]]) -> int:
    offers: list[str] = []
    for payload in payloads:
        if not isinstance(payload, Mapping):
            continue
        for source in payload.get("sourceList") or []:
            if isinstance(source, Mapping):
                value = str(source.get("sourceItemId") or "").strip()
                if value.isdigit():
                    offers.append(value)
                url = str(source.get("sourceUrl") or source.get("url") or "").strip()
                if url.startswith("http"):
                    offers.append(url)
        for key in ("sourceItemId", "oriItemId"):
            value = str(payload.get(key) or "").strip()
            if value.isdigit():
                offers.append(value)
        sku_map = payload.get("skuMap")
        for source in sku_map.values() if isinstance(sku_map, dict) else []:
            if isinstance(source, Mapping):
                value = str(source.get("sourceItemId") or "").strip()
                if value.isdigit():
                    offers.append(value)
    urls = [item if item.startswith("http") else f"https://detail.1688.com/offer/{item}.html"
            for item in offers]
    return add_links(db, urls)
def harvest_from_common_box(db: Session, rows: Iterable[Mapping[str, Any]]) -> int:
    candidates: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        title = str(row.get("title") or "").strip()
        for source in row.get("sourceList") or []:
            if not isinstance(source, Mapping):
                continue
            if str(source.get("source") or "").strip().lower() != "1688":
                continue
            value = str(source.get("sourceItemUrl") or "").strip()
            if not value:
                value = str(source.get("sourceItemId") or "").strip()
            if not value:
                continue
            candidates.setdefault(value, title)
    if not candidates:
        return 0
    added = add_links(db, candidates)
    if added:
        _attach_titles(db, candidates)
    return added
def _attach_titles(db: Session, titles: Mapping[str, str]) -> None:
    pool = _pool(db)
    links = pool.get("links") if isinstance(pool.get("links"), list) else []
    changed = False
    for item in links:
        if not isinstance(item, dict) or item.get("title"):
            continue
        url = str(item.get("url") or "")
        title = titles.get(url) or titles.get(offer_id(url))
        if title:
            item["title"] = title
            changed = True
    if changed:
        pool["links"] = links
        setting_service.put_isolated(LINK_POOL_KEY, pool, db=db)
def take_link(db: Session) -> dict[str, Any] | None:
    def _take(pool: Any) -> Any:
        data = pool if isinstance(pool, dict) else {}
        links = data.get("links") if isinstance(data.get("links"), list) else []
        usable = [item for item in links
                  if isinstance(item, Mapping)
                  and int(item.get("failed") or 0) < MAX_FAILURES]
        if not usable:
            return None
        usable.sort(key=lambda item: (int(item.get("failed") or 0),
                                      item.get("usedAt") or 0))
        chosen_url = str(usable[0].get("url") or "")
        picked: dict[str, Any] | None = None
        for item in links:
            if isinstance(item, dict) and str(item.get("url")) == chosen_url:
                item["usedAt"] = time.time()
                item["failed"] = int(item.get("failed") or 0) + 1
                picked = dict(item)
                break
        if picked is None:
            return None
        data["links"] = links
        _take.picked = picked  # type: ignore[attr-defined]
        return data
    _take.picked = None  # type: ignore[attr-defined]
    setting_service.mutate_isolated(LINK_POOL_KEY, _take, db=db)
    return _take.picked  # type: ignore[attr-defined]
def mark(db: Session, url: str, *, ok: bool) -> None:
    def _mark(pool: Any) -> Any:
        data = pool if isinstance(pool, dict) else {}
        links = data.get("links") if isinstance(data.get("links"), list) else []
        hit = False
        for item in links:
            if isinstance(item, dict) and str(item.get("url")) == str(url):
                if ok:
                    item["failed"] = 0
                    item["ok"] = int(item.get("ok") or 0) + 1
                    item["usedAt"] = time.time()
                else:
                    item["failed"] = MAX_FAILURES
                    item["usedAt"] = time.time()
                hit = True
        if not hit:
            return None
        data["links"] = links
        return data
    setting_service.mutate_isolated(LINK_POOL_KEY, _mark, db=db)
def _is_credential_error(exc: Exception) -> bool:
    code = str(getattr(exc, "code", "") or "").lower()
    text = str(exc or "").lower()
    if code in {"appnotfound", "invalidtoken", "tokenexpired",
                "appunauthorized", "unauthorized", "invalidappkey",
                "unauthorizedsource", "sourceunauthorized"}:
        return True
    return any(marker in text for marker in (
        "appnotfound", "应用不存在", "应用已禁用", "应用被禁用",
        "invalidtoken", "token 已失效", "令牌已失效", "未授权",
        "请先授权", "没有授权", "未绑定采集", "采集源未绑定",
        "未绑定采集源", "授权后采集",
    ))
def _credential_action_hint(text: str) -> str:
    return _credential_guidance(text)[0]
def _credential_guidance(text: str) -> tuple[str, str, str]:
    lowered = str(text or "").casefold()
    channel = ""
    for marker, name in (("阿里1688", "阿里1688"), ("1688", "阿里1688"),
                         ("淘宝", "淘宝/天猫"), ("天猫", "淘宝/天猫"),
                         ("拼多多", "拼多多"), ("抖店", "抖店"), ("tiktok", "TikTok")):
        if marker.casefold() in lowered:
            channel = name
            break
    if channel:
        return (f"该妙手账号还没有授权「{channel}」采集源，所以货源链接一律采集失败。",
                f"用这个账号登录妙手后台 →「采集/商品采集」→ 授权并绑定「{channel}」"
                "采集源；授权后重新认领即可（不用重装、重试也没用）。",
                channel)
    if any(word in lowered for word in ("应用不存在", "应用已禁用", "应用被禁用",
                                        "appnotfound")):
        return ("账号凭据在妙手侧已失效（应用不存在或已禁用）。",
                "让管理员到妙手开放平台确认该应用是否被禁用或删除，"
                "恢复后重新授权账号再认领。", "")
    return ("妙手拒绝了这个账号的授权（令牌失效或接口未授权）。",
            "到妙手后台重新授权该账号后重新认领；重试不会自己好。", "")
def _raise_permanent_collect_error(exc: MiaoshouError, url: str = "") -> None:
    message, action, channel = _credential_guidance(str(exc))
    raise CarrierError(
        message, accountReauth=True, permanent=True, needAuth=True,
        action=action, channel=channel,
        upstream=str(exc)[:200], link=url)
def _reconcile_claimed_draft(client: MiaoshouClient, common_id: int | None,
                             known_ids: set[int] | None, *,
                             rounds: int = 6, delay: float = 3.0) -> int | None:
    if known_ids is None:
        return None
    for attempt in range(rounds):
        found = _fresh_box_ids(client, common_id, known_ids)
        if found:
            return found[0]
        if attempt < rounds - 1:
            time.sleep(delay)
    return None
def _box_status_from_list(client: MiaoshouClient, common_id: int) -> str:
    try:
        listing = client.common_box_list(page_no=1, page_size=50)
    except Exception:  # noqa: BLE001 - 查不到就当还没好，下一轮再试
        return ""
    rows = (listing.get("data") or {}).get("detailList") or []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("commonCollectBoxDetailId")) == str(common_id):
            return str(row.get("status") or "").lower()
    return ""
def wait_until_collected(client: MiaoshouClient, common_id: int, *,
                         progress: Callable[[dict[str, Any]], None] | None = None,
                         rounds: int = COLLECT_SETTLE_ROUNDS) -> bool:
    for attempt in range(rounds):
        status = _box_status_from_list(client, common_id)
        if status:
            if progress:
                progress({"stage": "waiting", "commonId": common_id,
                          "status": status, "attempt": attempt + 1,
                          "rounds": rounds})
            if status in {"success", "collectsuccess", "skip"}:
                return True
            if status in {"fail", "collectfail"}:
                return False
        else:
            try:
                detail = client.common_box_detail(common_id)
            except MiaoshouError as exc:
                message = str(exc)
                if "已经采集" in message or "already" in message.lower():
                    return True
                if _is_credential_error(exc):
                    _raise_permanent_collect_error(exc)
                if progress:
                    progress({"stage": "waiting", "commonId": common_id,
                              "status": "collecting", "attempt": attempt + 1,
                              "rounds": rounds})
            else:
                data = detail.get("data") or {}
                info = data.get("editCommonCollectBoxDetail") or data
                detail_status = str(info.get("status") or "").lower()
                if detail_status in {"success", "collectsuccess", "skip"}:
                    return True
                if progress and detail_status:
                    progress({"stage": "waiting", "commonId": common_id,
                              "status": detail_status, "attempt": attempt + 1,
                              "rounds": rounds})
        time.sleep(COLLECT_SETTLE_SECONDS)
    return False
def find_in_common_box(client: MiaoshouClient, source_item_id: str) -> int | None:
    offer = str(source_item_id or "").strip()
    if not offer:
        return None
    try:
        listing = client.common_box_list(page_no=1, page_size=20, source_item_keyword=offer)
    except MiaoshouError as exc:
        if _is_credential_error(exc):
            _raise_permanent_collect_error(exc, offer)
        return None
    rows = (listing.get("data") or {}).get("detailList") or []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        status = str(row.get("status") or "").lower()
        if status in {"skip", "fail", "collectfail"}:
            continue
        for source in row.get("sourceList") or []:
            if isinstance(source, Mapping) and str(source.get("sourceItemId")) == offer:
                value = row.get("commonCollectBoxDetailId")
                if str(value).isdigit():
                    return int(value)
    return None
def claimed_detail_ids(response: Mapping[str, Any]) -> list[int]:
    data = response.get("data") or {}
    found: list[int] = []
    mapping = data.get("platformCollectBoxDetailIdMap") or {}
    for platform_map in mapping.values() if isinstance(mapping, Mapping) else []:
        if isinstance(platform_map, Mapping):
            for value in platform_map.values():
                if str(value).isdigit():
                    found.append(int(value))
        elif str(platform_map).isdigit():
            found.append(int(platform_map))
    for key in ("detailIds", "collectBoxDetailIds"):
        for value in data.get(key) or []:
            if str(value).isdigit():
                found.append(int(value))
    return found
def _fresh_box_ids(client: MiaoshouClient, common_id: int | None = None,
                   known_ids: set[int] | None = None) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    def remember(value: Any) -> None:
        if str(value).isdigit() and int(value) not in seen:
            seen.add(int(value))
            ids.append(int(value))
    def scan(page_size: int) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        try:
            for page_no in range(1, 4):
                listing = client.collect_box_list(page_no=page_no, page_size=page_size)
                rows = (listing.get("data") or {}).get("detailList") or []
                found.extend(row for row in rows if isinstance(row, Mapping))
                if len(rows) < page_size:
                    break
        except (MiaoshouError, ValueError):
            return []
        return found
    rows = scan(50)
    def collect(matching: list[dict[str, Any]]) -> None:
        for row in matching:
            value = row.get("collectBoxDetailId") or row.get("detailId")
            if known_ids is not None and str(value).isdigit() and int(value) in known_ids:
                continue
            remember(value)
    collect([row for row in rows
             if common_id is not None
             and str(row.get("commonCollectBoxDetailId") or "") == str(common_id)])
    if not ids:
        collect([row for row in rows
                 if not str(row.get("commonCollectBoxDetailId") or "")])
    return ids
def _collect_box_snapshot(client: MiaoshouClient, *,
                          page_size: int = 50) -> set[int] | None:
    found: set[int] = set()
    try:
        for page_no in range(1, 4):
            listing = client.collect_box_list(page_no=page_no, page_size=page_size)
            data = listing.get("data") or {}
            if not isinstance(data, Mapping):
                return None
            rows = data.get("detailList")
            if not isinstance(rows, list):
                return None
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                value = row.get("collectBoxDetailId") or row.get("detailId")
                if str(value).isdigit():
                    found.add(int(value))
            if len(rows) < page_size:
                break
    except (MiaoshouError, ValueError):
        return None
    return found
def _upstream_failure_hint(exc: MiaoshouError | None) -> str:
    kind = str(getattr(exc, "kind", "") or "")
    text = str(exc or "")
    if kind == "timeout":
        return "妙手接口超时"
    if kind == "rate_limit":
        return "妙手接口限流"
    if kind == "unreachable":
        return "连不上妙手接口"
    if kind == "gateway":
        return "妙手接口响应超时"
    if kind == "unknown":
        if "RemoteProtocol" in text or "Timeout" in text or "超时" in text:
            return "妙手接口超时"
        return "妙手接口连接中断"
    return "妙手接口不稳定"
def _is_retryable_copy_error(exc: MiaoshouError) -> bool:
    text = str(exc or "")
    if any(marker in text for marker in (
            "长度不能超过", "不能为空", "格式不正确", "参数错误",
            "不存在", "已被删除", "不能大于", "不能小于")):
        return False
    if exc.kind in {"gateway", "rate_limit", "timeout", "unknown", "unreachable"}:
        return True
    return exc.status is not None and exc.status >= 500
def _retry_pause_seconds(client: MiaoshouClient) -> float:
    breaker = getattr(client, "_breaker", None)
    remaining = 0
    if breaker is not None and hasattr(breaker, "gateway_open_for"):
        try:
            remaining = int(breaker.gateway_open_for())
        except Exception:  # noqa: BLE001 - 熔断器只是加速器，读不到就用默认停顿
            remaining = 0
    if remaining <= 0:
        return CARRIER_ITEM_RETRY_PAUSE_SECONDS
    return min(float(remaining) + 2.0,
               GATEWAY_COOLDOWN_MAX_SECONDS + CARRIER_ITEM_RETRY_PAUSE_SECONDS)
def _fill_attempt_retryable(result: Mapping[str, Any] | None,
                            exc: BaseException | None) -> bool:
    if exc is not None:
        if isinstance(exc, MiaoshouError):
            return _is_retryable_copy_error(exc)
        return False
    details = [row for row in ((result or {}).get("failureDetails") or [])
               if isinstance(row, Mapping)]
    if not details:
        return False
    return all(row.get("certain") is False for row in details)
def _sleep_unless_paused(seconds: float,
                         should_pause: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        if should_pause():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(1.0, remaining))
def collect_carriers(db: Session, client: MiaoshouClient, *, count: int,
                     progress: Callable[dict[str, Any], None] | None = None,
                     on_carrier: Callable[[int], None] | None = None,
                     max_rounds: int = 8,
                     preferred_urls: Iterable[str] | None = None,
                     should_stop: Callable[[], bool] | None = None,
                     ) -> list[int]:
    if count < 1:
        raise CarrierError("需要至少 1 个载体", required=0)
    preferred = [str(url).strip() for url in (preferred_urls or [])
                 if str(url or "").strip()]
    details: list[int] = []
    common_id = None
    try:
        listing = client.common_box_list(page_no=1, page_size=20)
        rows = (listing.get("data") or {}).get("detailList") or []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            status = str(row.get("status") or "").lower()
            value = row.get("commonCollectBoxDetailId")
            if status in {"success", "collectsuccess"} and str(value).isdigit():
                common_id = int(value)
                break
    except MiaoshouError as exc:
        if _is_credential_error(exc):
            message, action, channel = _credential_guidance(str(exc))
            raise CarrierError(message, accountReauth=True, permanent=True,
                               needAuth=True, action=action, channel=channel,
                               upstream=str(exc)[:200]) from exc
        raise CarrierError("读取当前账号的公共采集箱失败，请稍后重试") from exc
    url = ""
    failures = 0
    preferred_index = 0
    budget_started = time.monotonic()
    while len(details) < count and failures < max_rounds:
        if should_stop is not None and should_stop():
            break
        spent = time.monotonic() - budget_started
        if spent > COLLECT_TOTAL_BUDGET_SECONDS:
            raise CarrierError(
                f"准备商品资料超时（已用 {spent / 60:.0f} 分钟，"
                f"已建出 {len(details)} / {count} 件），"
                f"请稍后重试这 {max(1, count - len(details))} 件",
                available=len(details), required=count, spentSeconds=round(spent))
        if common_id is None and preferred_index < len(preferred):
            url = preferred[preferred_index]
            preferred_index += 1
            link = {"url": url}
        else:
            link = take_link(db) if common_id is None else None
        if common_id is None and link is None:
            raise CarrierError("公共采集箱没有可用商品，且没有可采集的货源链接",
                               available=len(details), required=count)
        if link:
            url = str(link.get("url") or "")
            offer = offer_id(url)
            common_id = find_in_common_box(client, offer) if offer else None
        if common_id:
            if progress:
                progress({"stage": "reuse", "link": url, "commonId": common_id,
                          "built": len(details), "need": count - len(details),
                          "attempt": failures + 1, "elapsed": round(spent)})
        else:
            if progress:
                progress({"stage": "collect", "link": url, "need": count - len(details),
                          "built": len(details), "attempt": failures + 1,
                          "elapsed": round(spent)})
            try:
                fetched = client.fetch_items([url])
            except MiaoshouError as exc:
                mark(db, url, ok=False)
                if _is_credential_error(exc):
                    if progress:
                        progress({"stage": "link_failed", "link": url,
                                  "error": str(exc)[:120], "permanent": True})
                    _raise_permanent_collect_error(exc, url)
                failures += 1
                if progress:
                    progress({"stage": "link_failed", "link": url,
                              "error": str(exc)[:120]})
                continue
            mapping = (fetched.get("data") or {}).get("sourceItemIdAndDetailIdMap") or {}
            ids = [int(value) for value in mapping.values() if str(value).isdigit()]
            if not ids:
                mark(db, url, ok=False)
                failures += 1
                if progress:
                    progress({"stage": "link_failed", "link": url,
                              "error": "采集未返回商品"})
                continue
            common_id = ids[0]
            if not wait_until_collected(client, common_id, progress=progress):
                mark(db, url, ok=False)
                failures += 1
                common_id = None
                if progress:
                    progress({"stage": "collect_failed", "link": url,
                              "built": len(details),
                              "attempt": failures, "elapsed": round(spent)})
                continue
        copies = min(count - len(details), 100)
        source_cache: dict[str, Any] = {}
        if progress:
            progress({"stage": "claim", "commonId": common_id, "copies": copies})
        before_ids = _collect_box_snapshot(client, page_size=200)
        new_ids: list[int] = []
        pending_copies = copies
        item_round = 0
        source_cursor = 0
        retry_targets: list[str] = []
        last_copy_error: MiaoshouError | None = None
        while pending_copies > 0 and item_round <= CARRIER_ITEM_RETRY_ROUNDS:
            deferred = 0
            round_targets: list[str | None] = list(retry_targets)
            retry_targets = []
            fresh_needed = pending_copies - len(round_targets)
            for _ in range(fresh_needed):
                if not preferred:
                    round_targets.append(None)
                    continue
                if source_cursor < len(preferred):
                    round_targets.append(preferred[source_cursor])
                else:
                    round_targets.append(preferred[-1])
                source_cursor += 1
            for target_index, target in enumerate(round_targets):
                if should_stop is not None and should_stop():
                    break
                if common_id and target:
                    override = source_link.override_common_box_source(
                        client, common_id, target, cache=source_cache)
                    if progress:
                        progress({"stage": "source_override",
                                  "commonId": common_id,
                                  "url": target,
                                  "index": target_index + 1,
                                  "total": len(round_targets),
                                  "changed": override.get("changed"),
                                  "error": override.get("error") or ""})
                    if not override.get("ok"):
                        logger.warning(
                            "载体货源链接覆盖失败 commonId=%s url=%s：%s",
                            common_id, target, override.get("error"))
                known_before = ((before_ids | set(new_ids))
                                if before_ids is not None else None)
                claimed_error: MiaoshouError | None = None
                claimed: Mapping[str, Any] = {}
                try:
                    claimed = client.claim_common_to_platform([(common_id, "tiktok", 1)])
                except MiaoshouError as exc:
                    if not _is_retryable_copy_error(exc):
                        raise CarrierError("复制结果未确认，请先检查采集箱，勿重复操作",
                                           available=len(details) + len(new_ids),
                                           required=count) from exc
                    claimed_error = exc
                returned_ids = list(dict.fromkeys(claimed_detail_ids(claimed)))
                if claimed_error is not None:
                    recovered = _reconcile_claimed_draft(client, common_id, known_before)
                    if recovered is not None:
                        logger.info(
                            "认领超时但已核出草稿 commonId=%s detailId=%s，按成功处理",
                            common_id, recovered)
                        if progress:
                            progress({"stage": "copy_reconciled", "commonId": common_id,
                                      "detailId": str(recovered),
                                      "reason": str(claimed_error)[:100]})
                        returned_ids = [recovered]
                    else:
                        deferred += 1
                        last_copy_error = claimed_error
                        retry_targets.append(target)
                        if progress:
                            progress({"stage": "copy_deferred",
                                      "commonId": common_id,
                                      "reason": str(claimed_error)[:120],
                                      "reconciled": False,
                                      "deferred": deferred})
                        continue
                if len(returned_ids) != 1 and known_before is not None:
                    for attempt in range(3):
                        readback = _fresh_box_ids(client, common_id, known_before)
                        if readback:
                            if len(readback) == 1:
                                returned_ids = readback
                            break
                        if attempt < 2:
                            time.sleep(1)
                invalid_receipt = len(returned_ids) != 1
                if (before_ids is not None and returned_ids
                        and returned_ids[0] in before_ids):
                    invalid_receipt = True
                if invalid_receipt:
                    recovered = _reconcile_claimed_draft(
                        client, common_id, known_before, rounds=3, delay=2.0)
                    if recovered is not None:
                        logger.info(
                            "复制回执不完整但已核出草稿 commonId=%s detailId=%s，按成功处理",
                            common_id, recovered)
                        returned_ids = [recovered]
                        invalid_receipt = False
                if invalid_receipt:
                    deferred += 1
                    retry_targets.append(target)
                    if progress:
                        progress({"stage": "copy_deferred", "commonId": common_id,
                                  "reason": "复制回执不完整", "reconciled": False,
                                  "deferred": deferred})
                    continue
                detail_id = returned_ids[0]
                if detail_id in new_ids or detail_id in details:
                    raise CarrierError("复制接口返回了重复商品 ID，请先检查采集箱，勿重复操作",
                                       commonId=common_id, available=len(details) + len(new_ids),
                                       required=count)
                new_ids.append(detail_id)
                if on_carrier:
                    on_carrier(detail_id)
            if should_stop is not None and should_stop():
                break
            if deferred == 0:
                pending_copies = 0
                break
            item_round += 1
            if item_round > CARRIER_ITEM_RETRY_ROUNDS:
                if last_copy_error is not None:
                    hint = _upstream_failure_hint(last_copy_error)
                    advice = "请稍后重试"
                    consequence = (f"（这次有 {deferred} 件没建成，已自动重试 "
                                   f"{CARRIER_ITEM_RETRY_ROUNDS} 轮并核对过采集箱）")
                elif deferred:
                    hint = "妙手没确认复制结果"
                    advice = "请稍后重试"
                    consequence = f"（有 {deferred} 件经核对未建出，可安全重试）"
                else:
                    hint = "妙手接口不稳定"
                    advice = "请稍后重试"
                    consequence = f"（这次有 {deferred} 件没建成）"
                raise CarrierError(
                    f"{hint}，{advice}{consequence}",
                    commonId=common_id, deferred=deferred,
                    available=len(details) + len(new_ids), required=count,
                    upstream=(str(last_copy_error)[:200] if last_copy_error else ""),
                    upstreamKind=str(getattr(last_copy_error, "kind", "") or ""),
                    retryRounds=CARRIER_ITEM_RETRY_ROUNDS)
            if progress:
                progress({"stage": "copy_retry_round", "commonId": common_id,
                          "round": item_round, "deferred": deferred})
            time.sleep(_retry_pause_seconds(client))
            pending_copies = deferred
        if url:
            mark(db, url, ok=True)
        before = len(details)
        for detail_id in new_ids:
            if len(details) >= count:
                break
            if detail_id not in details:
                details.append(detail_id)
        if (len(details) == before
                and not (should_stop is not None and should_stop())):
            raise CarrierError("复制接口未返回新的商品 ID，请先检查采集箱，勿重复操作",
                               commonId=common_id, required=count)
    if len(details) < count and not (should_stop is not None and should_stop()):
        raise CarrierError(
            f"妙手没建出足够的空草稿（建出 {len(details)} 个，需要 {count} 个），"
            "请先检查采集箱再重试",
            available=len(details), required=count)
    return details
def _readback_mismatches(client: MiaoshouClient, detail_id: int, shop_id: int,
                         body: Mapping[str, Any], product: Mapping[str, Any], *,
                         strict: bool = False) -> list[str]:
    from services import pre_save_check, readback_check
    try:
        snapshot, _block, _md5 = _carrier_snapshot(
            client, detail_id, shop_id, str(product.get("site") or "MY"))
    except (MiaoshouError, ValueError, errors.AppError) as exc:
        return [f"readbackUnavailable({type(exc).__name__}: {str(exc)[:60]})"]
    if not isinstance(snapshot, Mapping):
        return [f"readbackUnavailable(响应不是对象: {type(snapshot).__name__})"]
    data = snapshot.get("data") or {}
    if not isinstance(data, Mapping):
        return [f"readbackUnavailable(data 不是对象: {type(data).__name__})"]
    nested = data.get("data")
    actual = (data.get("shopCollectItemInfo")
              or data.get("siteCollectItemInfo")
              or data.get("collectItemInfo")
              or (nested.get("shopCollectItemInfo") if isinstance(nested, Mapping) else None)
              or {})
    if not isinstance(actual, Mapping) or not actual:
        return ["readbackUnavailable(读回里没有商品信息)"]
    coverage = (product.get("translation") or {}).get("coverage") or {}
    payload = dict(body)
    payload.pop("detailId", None)
    notes_only_images = (
        pre_save_check.detail_images_only(readback_check.extract_detail_image_urls(
            payload.get("notes"))) == payload.get("notes")
        if str(payload.get("notes") or "").strip() else False
    )
    try:
        issues = readback_check.readback_issues(
            payload, actual, payload, coverage,
            pricing_enabled=True,
            translate_images=notes_only_images,
        )
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return [f"readbackUnavailable(比较失败: {type(exc).__name__})"]
    ignored = ({"categoryCid", "translations"} if strict
               else {"categoryCid", "prices", "translations"})
    return [item for item in issues if str(item).strip() not in ignored]
def target_warehouse_id(client: MiaoshouClient, shop_id: int) -> str:
    try:
        listing = client.warehouse_list([int(shop_id)])
    except (MiaoshouError, ValueError) as exc:
        raise CarrierError(f"读取店铺仓库失败：{str(exc)[:80]}") from None
    for shop in (listing.get("data") or {}).get("shopWarehouseList") or []:
        if str(shop.get("shopId")) != str(shop_id):
            continue
        warehouses = shop.get("warehouseList") or []
        for warehouse in warehouses:
            if str(warehouse.get("isDefault")) == "1" and warehouse.get("warehouseId"):
                return str(warehouse["warehouseId"])
        for warehouse in warehouses:
            if warehouse.get("warehouseId"):
                return str(warehouse["warehouseId"])
    raise CarrierError(f"店铺 {shop_id} 没有可用仓库", shopId=str(shop_id))
def _category_leaf_ok(item: Mapping[str, Any]) -> bool:
    return str(item.get("isLastLevel")) == "1" and not item.get("disabled")
def resolve_leaf_cid(client: MiaoshouClient, cid: Any, site: str = "MY",
                     name_hint: str = "",
                     tree: Mapping[str, Any] | bool | None = None,
                     title: str = "") -> Any:
    text = str(cid or "").strip()
    if not text:
        return cid
    if tree is None:
        try:
            tree = client.category_tree(site)
        except Exception as exc:  # noqa: BLE001 - 拿不到类目树就别改，让上游自己报
            logger.warning("查类目树失败，保持原 cid=%s：%s", text, exc)
            return cid
    if tree is False:
        return cid
    flat: list[dict[str, Any]] = []
    def walk(node: Any) -> None:
        for value in (node or {}).values():
            if not isinstance(value, dict):
                continue
            flat.append(value)
            walk(value.get("children"))
    walk((tree.get("data") or {}).get("cateTree"))
    by_cid = {str(item.get("cid")): item for item in flat}
    node = by_cid.get(text)
    if node is not None and _category_leaf_ok(node):
        return node.get("cid")
    hint = str(name_hint or "").strip().casefold()
    def _names_of(item: Mapping[str, Any]) -> set[str]:
        return {str(item.get("name") or "").strip().casefold(),
                str(item.get("nameChinese") or "").strip().casefold()} - {""}
    def _label_of(item: Mapping[str, Any]) -> str:
        return str(item.get("nameChinese") or item.get("name") or item.get("cid") or "")
    def exact_hit(leaves: list[dict[str, Any]]) -> Any:
        if not hint:
            return None
        hits = [item for item in leaves
                if _category_leaf_ok(item) and hint in _names_of(item)]
        cids = list(dict.fromkeys(str(item.get("cid")) for item in hits))
        return hits[0].get("cid") if len(cids) == 1 else None
    def title_hit(leaves: list[dict[str, Any]]) -> Any:
        folded = str(title or "").strip().casefold()
        if not folded or not leaves:
            return None
        from services.category_service import CATEGORY_RULES
        for words, names in CATEGORY_RULES:
            if not any(str(word).casefold() in folded for word in words):
                continue
            wanted = {str(name).strip().casefold() for name in names}
            hits = [item for item in leaves if _names_of(item) & wanted]
            cids = list(dict.fromkeys(str(item.get("cid")) for item in hits))
            if len(cids) == 1:
                return hits[0].get("cid")
        return None
    def leaves_under(item: Mapping[str, Any]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        stack = [child for child in (item.get("children") or {}).values()
                 if isinstance(child, dict)]
        while stack:
            current = stack.pop(0)
            if _category_leaf_ok(current):
                found.append(current)
            else:
                stack.extend(child for child in (current.get("children") or {}).values()
                             if isinstance(child, dict))
        return found
    if node is not None:
        leaves = leaves_under(node)
        if len(leaves) == 1:
            logger.info("类目 %s 是父级，只有一个叶子后代 %s，改用它",
                        text, leaves[0].get("cid"))
            return leaves[0].get("cid")
        matched = exact_hit(leaves)
        if matched is not None:
            logger.info("类目 %s 是父级，按类目名「%s」选中叶子 %s",
                        text, name_hint, matched)
            return matched
        matched = title_hit(leaves)
        if matched is not None:
            logger.info("类目 %s 是父级，按标题品类词选中叶子 %s（标题：%s）",
                        text, matched, str(title or "")[:60])
            return matched
        candidates = "、".join(f"{c.get('cid')}:{_label_of(c)}" for c in leaves[:8])
        logger.warning(
            "类目 %s（%s）是父级，%d 个叶子无法由类目名/标题确定，保持原 cid"
            "（候选：%s）—— 妙手会报类目不存在，请在界面上选叶子类目",
            text, _label_of(node), len(leaves), candidates or "无")
        return cid
    matched = exact_hit([item for item in flat if _category_leaf_ok(item)])
    if matched is not None:
        logger.info("类目 %s 不在站点 %s 的类目树里，按类目名「%s」选中叶子 %s",
                    text, site, name_hint, matched)
        return matched
    logger.warning("类目 %s 不在站点 %s 的类目树里，也无法按类目名确定，保持原值",
                   text, site)
    return cid
def remap_sku_to_carrier(payload: dict[str, Any],
                         carrier_info: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    data = deepcopy(dict(payload))
    notes: list[str] = []
    our_props = [p for p in (data.get("skuPropertyList") or []) if isinstance(p, Mapping)]
    carrier_props = [p for p in (carrier_info.get("skuPropertyList") or [])
                     if isinstance(p, Mapping)]
    if not our_props or not carrier_props:
        return data, ["载体或商品缺规格，跳过重映射"]
    pairs: list[tuple[int, int]] = []
    used_carrier: set[int] = set()
    for our_dim, our_prop in enumerate(our_props):
        our_name = _norm(our_prop.get("propName") or our_prop.get("attrName"))
        matched = None
        for c_dim, c_prop in enumerate(carrier_props):
            if c_dim in used_carrier:
                continue
            c_name = _norm(c_prop.get("propName") or c_prop.get("attrName"))
            if our_name and c_name and our_name == c_name:
                matched = c_dim
                break
        if matched is not None:
            used_carrier.add(matched)
            pairs.append((our_dim, matched))
    for our_dim in range(len(our_props)):
        if any(p[0] == our_dim for p in pairs):
            continue
        for c_dim in range(len(carrier_props)):
            if c_dim in used_carrier:
                continue
            used_carrier.add(c_dim)
            pairs.append((our_dim, c_dim))
            break
    id_maps: dict[str, str] = {}
    for our_dim, c_dim in pairs:
        our_values = [av for av in (our_props[our_dim].get("attrValueList") or [])
                      if isinstance(av, Mapping)]
        c_values = [av for av in (carrier_props[c_dim].get("attrValueList") or [])
                    if isinstance(av, Mapping)]
        if not our_values or not c_values:
            continue
        by_name: dict[str, str] = {}
        for c_av in c_values:
            cid = str(c_av.get("attrValueId") or "").strip()
            if cid:
                by_name[_norm(c_av.get("attrValue"))] = cid
        for index, our_av in enumerate(our_values):
            our_id = str(our_av.get("attrValueId") or "").strip()
            if not our_id:
                continue
            key = _norm(our_av.get("attrValue"))
            target = by_name.get(key)
            if target is None and key:
                for c_name, cid in by_name.items():
                    if c_name and (c_name in key or key in c_name):
                        target = cid
                        break
            if target is None and len(our_values) == len(c_values):
                target = str(c_values[index].get("attrValueId") or "").strip() or None
            if target:
                id_maps[our_id] = target
    if not id_maps:
        return data, ["没有可映射的规格 id"]
    old_map = data.get("skuMap") or {}
    new_map: dict[str, Any] = {}
    merged_dup = 0
    if isinstance(old_map, Mapping):
        for key, value in old_map.items():
            parts = [x.strip() for x in str(key).split(";") if x.strip()]
            new_parts = [id_maps.get(p, p) for p in parts]
            new_key = ";" + ";".join(new_parts) + ";"
            if new_key in new_map:
                merged_dup += 1
                continue
            new_map[new_key] = value
        data["skuMap"] = new_map
    rebuilt_props = []
    for our_dim, c_dim in sorted(pairs):
        our_prop = dict(our_props[our_dim])
        c_prop = carrier_props[c_dim]
        our_values = [av for av in (our_prop.get("attrValueList") or [])
                      if isinstance(av, Mapping)]
        c_values = [av for av in (c_prop.get("attrValueList") or [])
                    if isinstance(av, Mapping)]
        by_id = {str(av.get("attrValueId") or ""): av for av in c_values}
        new_values = []
        for our_av in our_values:
            new_av = dict(our_av)
            our_id = str(our_av.get("attrValueId") or "").strip()
            target = id_maps.get(our_id)
            if target:
                new_av["attrValueId"] = target
                src = by_id.get(target)
                if src is not None and str(src.get("attrValue") or "").strip():
                    new_av["attrValue"] = src.get("attrValue")
            new_values.append(new_av)
        seen_ids: set[str] = set()
        deduped = []
        for av in new_values:
            vid = str(av.get("attrValueId") or "")
            if vid and vid in seen_ids:
                continue
            if vid:
                seen_ids.add(vid)
            deduped.append(av)
        our_prop["attrValueList"] = deduped
        for field in ("attrId", "propId", "attrName", "propName"):
            if c_prop.get(field) not in (None, ""):
                our_prop[field] = c_prop[field]
        rebuilt_props.append(our_prop)
    data["skuPropertyList"] = rebuilt_props
    notes.append("规格id重映射%d个" % len(id_maps))  # noqa: UP031
    if merged_dup:
        notes.append("合并重复SKU%d条" % merged_dup)  # noqa: UP031
    return data, notes
def align_spec_names(payload: dict[str, Any],
                     carrier_info: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    data = deepcopy(dict(payload))
    notes: list[str] = []
    our_props = [p for p in (data.get("skuPropertyList") or []) if isinstance(p, dict)]
    carrier_props = [p for p in (carrier_info.get("skuPropertyList") or [])
                     if isinstance(p, Mapping)]
    if not our_props or not carrier_props:
        return data, []
    carrier_by_kind: dict[str, Mapping[str, Any]] = {}
    for prop in carrier_props:
        k = _kind(prop.get("attrName") or prop.get("propName"))
        if k and k not in carrier_by_kind:
            carrier_by_kind[k] = prop
    for index, prop in enumerate(our_props):
        our_name = prop.get("attrName") or prop.get("propName")
        target = None
        k = _kind(our_name)
        if k:
            target = carrier_by_kind.get(k)
        if target is None and index < len(carrier_props):
            target = carrier_props[index]
        if target is None:
            continue
        carrier_name = target.get("attrName")
        carrier_prop_name = target.get("propName")
        if carrier_name and prop.get("attrName") != carrier_name:
            prop["attrName"] = carrier_name
            notes.append("attrName→%s" % carrier_name)  # noqa: UP031
        if carrier_prop_name and prop.get("propName") != carrier_prop_name:
            prop["propName"] = carrier_prop_name
        if target.get("attrId") not in (None, ""):
            prop["attrId"] = target.get("attrId")
    data["skuPropertyList"] = our_props
    return data, notes
class _TtlCache:
    def __init__(self, ttl_seconds: float) -> None:
        self._data: dict = {}
        self._ts: dict = {}
        self._ttl = ttl_seconds
    def get(self, key: Any) -> Any:
        ts = self._ts.get(key)
        if ts is None:
            return None
        if time.monotonic() - ts > self._ttl:
            self._data.pop(key, None)
            self._ts.pop(key, None)
            return None
        return self._data.get(key)
    def __setitem__(self, key: Any, value: Any) -> None:
        self._data[key] = value
        self._ts[key] = time.monotonic()
_CATEGORY_ATTR_CACHE: _TtlCache = _TtlCache(ttl_seconds=3600)
def category_sale_attrs(client: MiaoshouClient, cid: Any, site: str,
                        shop_id: int, *, strict: bool = False) -> dict[str, str]:
    try:
        shop_int = int(shop_id)
    except (TypeError, ValueError):
        logger.warning("category_sale_attrs 收到非法 shop_id=%r，跳过", shop_id)
        return {}
    key = (str(site or "MY").upper(), str(cid or ""), shop_int)
    cached = _CATEGORY_ATTR_CACHE.get(key)
    if cached:
        return cached
    result: dict[str, str] = {}
    if not str(cid or "").strip():
        return result
    FALLBACK = {"color": "100000", "colorName": "Warna",
                "size": "100007", "sizeName": "Saiz"}
    try:
        meta = client.category_metadata(site or "MY", str(cid), [shop_int])
        data = meta.get("data") or {}
        block = data.get("categoryMetadata") or data
        for item in (block.get("categorySaleAttrList") or []):
            if not isinstance(item, Mapping):
                continue
            attr_id = str(item.get("attrId") or "").strip()
            if not attr_id:
                continue
            name = str(item.get("name") or "").lower()
            alias = str(item.get("attributeNameAlias") or "")
            if "warna" in name or "color" in name or "颜色" in alias:
                result.setdefault("color", attr_id)
                result.setdefault("colorName", str(item.get("name") or ""))
            elif "saiz" in name or "size" in name or "尺码" in alias or "尺寸" in alias:
                result.setdefault("size", attr_id)
                result.setdefault("sizeName", str(item.get("name") or ""))
    except Exception as exc:  # noqa: BLE001 - 拿不到就退化到载体里的值
        logger.warning("读取类目 %s 规格定义失败：%s", cid, exc)
        if strict:
            logger.info("类目 %s 元数据不可用，attrId 使用内置已知值", cid)
            return dict(FALLBACK)
        return result
    if result:
        _CATEGORY_ATTR_CACHE[key] = result
    return result
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
def _short_labels(label: str) -> list[str]:
    found: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in str(label or ""):
        if ch in "(（【[":
            depth += 1
            buf = []
            continue
        if ch in ")）】]":
            if depth > 0:
                inner = "".join(buf).strip()
                if inner:
                    found.append(inner)
                depth -= 1
                buf = []
            continue
        if depth > 0:
            buf.append(ch)
    outside = "".join(
        ch for ch in str(label or "")
        if ch not in "(（【[])）】]"
    ).strip()
    if outside and outside not in found:
        found.append(outside)
    return found
def normalize_spec_for_save(payload: dict[str, Any],
                            carrier_info: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    data = deepcopy(dict(payload))
    notes: list[str] = []
    clean = (carrier_info.get("shopCollectItemInfo")
             or carrier_info.get("collectItemInfo")
             or carrier_info) if isinstance(carrier_info, Mapping) else {}
    our_props = [p for p in (data.get("skuPropertyList") or []) if isinstance(p, Mapping)]
    if not our_props:
        return data, ["无规格"]
    def looks_like_size(values: list[Mapping[str, Any]]) -> bool:
        hits = 0
        for av in values:
            label = str(av.get("attrValue") or "").strip()
            if not label:
                continue
            upper = label.upper()
            if upper in ("XS", "S", "M", "L", "XL", "XXL", "XXXL", "2XL",  # noqa: SIM114
                         "3XL", "FREE", "F"):
                hits += 1
            elif _SIZE_PATTERN.match(label):
                hits += 1
        return bool(values) and hits * 2 >= len(values)
    carrier_by_kind: dict[str, Mapping[str, Any]] = {}
    for prop in (clean.get("skuPropertyList") or []):
        if not isinstance(prop, Mapping):
            continue
        k = _kind(prop.get("attrName") or prop.get("propName"))
        if not k:
            aid = str(prop.get("attrId") or "").strip()
            if aid == "100000":
                k = "color"
            elif aid == "100007":
                k = "size"
        if k and k not in carrier_by_kind:
            carrier_by_kind[k] = prop
    strict_props: list[dict[str, Any]] = []
    for dim, prop in enumerate(our_props):
        values = [av for av in (prop.get("attrValueList") or []) if isinstance(av, Mapping)]
        k = _kind(prop.get("attrName") or prop.get("propName"))
        if not k:
            k = "size" if looks_like_size(values) else "color"
        src = carrier_by_kind.get(k) or {}
        attr_id = str(src.get("attrId") or prop.get("attrId") or "").strip()
        fallback_name = str(clean.get(f"_{k}AttrName") or "").strip()
        attr_name = (str(src.get("attrName") or "").strip()
                     or fallback_name
                     or str(prop.get("attrName") or "").strip())
        if not attr_id:
            attr_id = str(clean.get(f"_{k}AttrId") or "").strip()
            if fallback_name:
                attr_name = fallback_name
        seen_labels: set[str] = set()
        if attr_id == "100000":
            attr_name = "Warna"
        elif attr_id == "100007":
            attr_name = "Saiz"
        entry = {
            "attrId": attr_id,
            "attrName": attr_name,
            "attrValueList": [],
        }
        def draft_original(label: str, position: int = -1):
            for dav in (src.get("attrValueList") or []):  # noqa: B023
                if not isinstance(dav, Mapping):
                    continue
                if str(dav.get("attrValue") or "").strip() == label:
                    return label, str(dav.get("attrValueId") or "").strip()
            own_id = str(av.get("attrValueId") or "").strip()  # noqa: B023
            return label, own_id
        _pos = -1
        for av in values:
            label = str(av.get("attrValue") or "").strip()
            if not label:
                continue
            _pos += 1
            original_label, original_id = draft_original(label, position=_pos)
            if original_label and original_label != label:
                label = original_label
                if original_id:
                    av = dict(av, attrValueId=original_id)
            key = label.casefold().replace(" ", "")
            if key in seen_labels:
                continue
            seen_labels.add(key)
            our_id = str(av.get("attrValueId") or "").strip()
            if not our_id:
                our_id = hashlib.md5(
                    ("%s|%s" % (attr_id, label)).encode("utf-8")).hexdigest()[:10]  # noqa: UP031
            img = (av.get("imgUrl")
                   or av.get("imageUrl")
                   or (av.get("imgUrls") or [None])[0]
                   or "")
            _is_color_dim = (str(attr_id or "") == "100000"
                             or str(entry.get("attrName") or "").casefold() in
                             ("warna", "color", "colour", "颜色", "色彩"))
            entry["attrValueList"].append({
                "attrValueId": our_id,
                "attrValue": label,
                "imgUrl": str(img or "") if _is_color_dim else "",
            })
        if not entry["attrValueList"]:
            notes.append("维度%d规格值为空，跳过" % dim)  # noqa: UP031
            continue
        strict_props.append(entry)
        if not attr_id:
            notes.append("维度%d缺attrId" % dim)  # noqa: UP031
    our_dim_ids = [
        {str(av.get("attrValueId") or "") for av in (p.get("attrValueList") or [])
         if isinstance(av, Mapping)}
        for p in strict_props
    ]
    id_to_dim: dict[str, int] = {}
    for dim_index, ids in enumerate(our_dim_ids):
        for vid in ids:
            id_to_dim.setdefault(vid, dim_index)
    name_to_new: dict[str, str] = {}
    old_id_to_name: dict[str, str] = {}
    for prop in our_props:
        for av in (prop.get("attrValueList") or []):
            if isinstance(av, Mapping):
                vid = str(av.get("attrValueId") or "").strip()
                label = str(av.get("attrValue") or "").strip()
                if vid and label:
                    old_id_to_name[vid] = label.casefold().replace(" ", "")
    for prop in strict_props:
        for av in (prop.get("attrValueList") or []):
            label = str(av.get("attrValue") or "").strip()
            if label:
                vid = str(av.get("attrValueId") or "")
                name_to_new[label.casefold().replace(" ", "")] = vid
                if len(label) > 2:
                    for short in _short_labels(label):
                        name_to_new.setdefault(short.casefold().replace(" ", ""), vid)
    old_map = data.get("skuMap") or {}
    new_map: dict[str, Any] = {}
    dropped = 0
    merged = 0
    if isinstance(old_map, Mapping):
        for key, value in old_map.items():
            parts = [x.strip() for x in str(key).split(";") if x.strip()]
            if len(parts) != len(strict_props):
                dropped += 1
                continue
            mapped = []
            ok = True
            for part in parts:
                if part in id_to_dim:
                    mapped.append(part)
                    continue
                by_name = name_to_new.get(part.casefold().replace(" ", ""))
                if by_name:
                    mapped.append(by_name)
                    continue
                label_key = old_id_to_name.get(part)
                new_id = name_to_new.get(label_key) if label_key else None
                if not new_id:
                    ok = False
                    break
                mapped.append(new_id)
            if not ok or len(mapped) != len(strict_props):
                dropped += 1
                continue
            dims = [id_to_dim.get(x) for x in mapped]
            if any(d is None for d in dims) or len(set(dims)) != len(dims):
                dropped += 1
                continue
            ordered = sorted(mapped)
            new_key = ";" + ";".join(ordered) + ";"
            if new_key in new_map:
                merged += 1
                continue
            new_map[new_key] = value
    data["skuPropertyList"] = strict_props
    data["skuMap"] = new_map
    for junk in ("colorMap", "sizeMap", "colorPropName", "sizePropName"):
        data.pop(junk, None)
    notes.append("规格SKU规范化%d条" % len(new_map))  # noqa: UP031
    if dropped:
        notes.append("丢弃无法对齐%d条" % dropped)  # noqa: UP031
    if merged:
        notes.append("合并重复%d条" % merged)  # noqa: UP031
    return data, notes
def adapt_payload(payload: Mapping[str, Any], *, shop_id: int,
                  warehouse_id: str, leaf_cid: Any = None) -> dict[str, Any]:
    body = deepcopy(dict(payload))
    body["shopId"] = int(shop_id)
    cod = body.get("isCodOpen")
    if isinstance(cod, bool):
        body["isCodOpen"] = "1" if cod else "0"
    elif cod in (None, ""):
        body["isCodOpen"] = "1"
    else:
        text = str(cod).strip()
        body["isCodOpen"] = text if text in ("0", "1") else "1"
    import re as _re
    _cjk = _re.compile(r"[\u4e00-\u9fa5]")
    for field in ("brandName", "categoryName"):
        value = body.get(field)
        if isinstance(value, str) and _cjk.search(value):
            body.pop(field, None)
    for prop in body.get("skuPropertyList") or []:
        if isinstance(prop, dict):
            prop.pop("propName", None)
            prop.pop("propId", None)
    for field in ("colorPropName", "sizePropName"):
        value = body.get(field)
        if isinstance(value, str) and _cjk.search(value):
            body.pop(field, None)
    if leaf_cid not in (None, ""):
        body["cid"] = leaf_cid
    normalize_season_attributes(body)
    skus = body.get("skuMap") or {}
    if isinstance(skus, dict):
        if body.get("weight") in (None, ""):
            sku_weights: set[Decimal] = set()
            complete_weights = True
            active_skus = 0
            for sku in skus.values():
                if not isinstance(sku, dict) or str(sku.get("isDelete", "0")) == "1":
                    continue
                active_skus += 1
                try:
                    sku_weight = Decimal(str(sku.get("weight")))
                except (InvalidOperation, TypeError, ValueError):
                    complete_weights = False
                    break
                if not sku_weight.is_finite() or sku_weight <= 0:
                    complete_weights = False
                    break
                sku_weights.add(sku_weight)
            if complete_weights and active_skus and len(sku_weights) == 1:
                body["weight"] = float(next(iter(sku_weights)))
        for sku in skus.values():
            if not isinstance(sku, dict):
                continue
            item_num = sku.get("itemNum")
            if item_num is not None:
                text = str(item_num)
                if len(text) > SKU_ITEM_NUM_MAX:
                    sku["itemNum"] = text[:SKU_ITEM_NUM_MAX]
            mapping = sku.get("shopIdToWarehouseIdAndStockMap")
            if not isinstance(mapping, dict):
                stock = str(sku.get("stock") or "0")
                sku["shopIdToWarehouseIdAndStockMap"] = {str(shop_id): {warehouse_id: stock}}
                continue
            stock_total = 0
            for warehouse_map in mapping.values():
                if isinstance(warehouse_map, dict):
                    for value in warehouse_map.values():
                        try:
                            stock_total += int(float(value))
                        except (TypeError, ValueError):
                            continue
            if not stock_total:
                try:
                    stock_total = int(float(sku.get("stock") or 0))
                except (TypeError, ValueError):
                    stock_total = 0
            sku["shopIdToWarehouseIdAndStockMap"] = {
                str(shop_id): {warehouse_id: str(stock_total)}}
            sku["stock"] = stock_total
    return body
def _ensure_carrier_bound_to_shop(client: MiaoshouClient, detail_id: int,
                                  shop_id: int, site: str) -> None:
    try:
        client.claim_to_shop([detail_id], [shop_id])
        logger.info("载体 %s 已绑定预发布店铺 %s（站点 %s）", detail_id, shop_id, site)
    except AttributeError:
        logger.debug("client 不支持 claim_to_shop，跳过预绑定 detailId=%s", detail_id)
    except MiaoshouError as exc:
        logger.info("载体 %s 绑定店铺 %s 时上游返回：%s（继续尝试读取）",
                    detail_id, shop_id, str(exc)[:120])
def _carrier_snapshot(client: MiaoshouClient, detail_id: int, shop_id: int,
                      site: str) -> tuple[dict[str, Any], Mapping[str, Any], Any]:
    shop_error: Exception | None = None
    try:
        snapshot = client.shop_detail(detail_id, shop_id)
        block = snapshot.get("data") or {}
        if block.get("ossMd5"):
            return snapshot, block, block.get("ossMd5")
        shop_error = CarrierError("载体缺少 ossMd5", detailId=str(detail_id))
    except MiaoshouError as exc:
        shop_error = exc
    try:
        snapshot = client.site_detail(detail_id, site)
        block = snapshot.get("data") or {}
        if block.get("ossMd5"):
            logger.info("载体 %s 是 site 维度（%s），改用站点接口读取", detail_id, site)
            return snapshot, block, block.get("ossMd5")
        raise CarrierError("载体缺少 ossMd5", detailId=str(detail_id))
    except (MiaoshouError, AttributeError):
        raise shop_error from None
def strict_readback_batching_disabled() -> bool:
    import os
    return os.getenv("AOHUANG_BATCH_BIND_CARRIERS", "1").strip() == "0"
def fill_carriers(client: MiaoshouClient, carriers: Iterable[int],
                  payloads: Iterable[Mapping[str, Any]], *, shop_id: int,
                  progress: Callable[[dict[str, Any]], None] | None = None,
                  verify_readback: bool = False,
                  strict_readback: bool = False,
                  warehouse_id: str | None = None,
                  category_trees: dict[str, Mapping[str, Any] | bool] | None = None,
                  ) -> dict[str, Any]:
    carrier_list = list(carriers)
    payload_list = list(payloads)
    if len(carrier_list) != len(payload_list):
        raise CarrierError("载体数量与商品数量不一致",
                           carriers=len(carrier_list), payloads=len(payload_list))
    if warehouse_id is None:
        from services.warehouse_cache import cached_warehouse_id
        warehouse_id = cached_warehouse_id(client, shop_id)
    if progress:
        progress({"stage": "warehouse", "shopId": shop_id, "warehouseId": warehouse_id})
    saved: list[int] = []
    saved_sources: list[int] = []
    failures: list[str] = []
    failure_details: list[dict[str, Any]] = []
    price_adjustments: list[dict[str, Any]] = []
    bound_batch = False
    if carrier_list and not strict_readback_batching_disabled():
        try:
            client.claim_to_shop(list(carrier_list), [int(shop_id)])
            bound_batch = True
            logger.info("整批 %s 个载体已一次绑定预发布店铺 %s",
                        len(carrier_list), shop_id)
        except (MiaoshouError, AttributeError) as exc:
            logger.info("整批绑定预发布店铺失败（改逐件绑定）：%s", str(exc)[:120])
    for index, (detail_id, payload) in enumerate(
            zip(carrier_list, payload_list, strict=True)):
        if progress:
            progress({"stage": "fill" if verify_readback else "saving",
                      "detailId": detail_id})
        try:
            site = str(payload.get("site") or "MY")
            if not bound_batch:
                _ensure_carrier_bound_to_shop(client, detail_id, shop_id, site)
            snapshot, block, oss_md5 = _carrier_snapshot(
                client, detail_id, shop_id, site)
            if not oss_md5:
                raise CarrierError("载体缺少 ossMd5", detailId=str(detail_id))
            cached_tree = None
            if category_trees is not None:
                if site not in category_trees:
                    try:
                        category_trees[site] = client.category_tree(site)
                    except Exception as exc:  # noqa: BLE001 - preserve current cid on lookup failure
                        logger.warning("查类目树失败，保持商品类目：%s", exc)
                        category_trees[site] = False
                cached_tree = category_trees[site]
            leaf_cid = resolve_leaf_cid(
                client, payload.get("cid"), site=site,
                name_hint=str(payload.get("categoryNameCn") or payload.get("categoryName") or ""),
                tree=cached_tree,
                title=str(payload.get("title") or ""))
            carrier_info = (block.get("shopCollectItemInfo")
                            or block.get("collectItemInfo")
                            or block)
            attrs = category_sale_attrs(client, payload.get("cid"), site, shop_id)
            enriched = dict(carrier_info or {})
            if attrs:
                enriched["_colorAttrId"] = attrs.get("color", "")
                enriched["_colorAttrName"] = attrs.get("colorName", "")
                enriched["_sizeAttrId"] = attrs.get("size", "")
                enriched["_sizeAttrName"] = attrs.get("sizeName", "")
                props = []
                for item in (enriched.get("skuPropertyList") or []):
                    if not isinstance(item, Mapping):
                        continue
                    new_item = dict(item)
                    probe = str(item.get("attrName") or "") + str(item.get("propName") or "")
                    values = [av for av in (item.get("attrValueList") or [])
                              if isinstance(av, Mapping)]
                    size_hits = sum(
                        1 for av in values
                        if str(av.get("attrValue") or "").strip().upper()
                        in ("XS", "S", "M", "L", "XL", "XXL", "XXXL", "2XL",
                            "3XL", "FREE", "F")
                        or (str(av.get("attrValue") or "").strip()
                            and len(str(av.get("attrValue") or "").strip()) <= 6
                            and any(ch.isdigit() for ch in str(av.get("attrValue") or "")))
                    )
                    is_size = bool(values) and size_hits * 2 >= len(values)
                    if "saiz" in probe.lower() or "尺码" in probe or "尺寸" in probe:
                        is_size = True
                    elif "warna" in probe.lower() or "颜色" in probe:
                        is_size = False
                    if is_size:
                        new_item["attrId"] = attrs.get("size") or new_item.get("attrId")
                        if attrs.get("sizeName"):
                            new_item["attrName"] = attrs["sizeName"]
                    else:
                        new_item["attrId"] = attrs.get("color") or new_item.get("attrId")
                        if attrs.get("colorName"):
                            new_item["attrName"] = attrs["colorName"]
                    props.append(new_item)
                if props:
                    enriched["skuPropertyList"] = props
            normalized, spec_notes = normalize_spec_for_save(payload, enriched)
            if progress and spec_notes:
                progress({"stage": "spec", "detailId": detail_id,
                          "notes": spec_notes})
            body = adapt_payload(normalized, shop_id=shop_id, warehouse_id=warehouse_id,
                                 leaf_cid=leaf_cid)
            body["detailId"] = detail_id
            cost_floor_retries = 0
            version_refresh_count = 0
            while True:
                try:
                    client.save_shop(detail_id, shop_id, oss_md5, body)
                    break
                except MiaoshouError as exc:
                    price_change = None
                    if cost_floor_retries < MAX_COST_FLOOR_RETRIES:
                        price_change = _raise_price_to_reported_floor(body, exc)
                    if price_change is not None:
                        price_adjustments.append({"sourceIndex": index, **price_change})
                        cost_floor_retries += 1
                        continue
                    text = str(exc)
                    is_version_conflict = (
                        "变动" in text or "重新打开" in text or "ossMd5" in text.lower())
                    if (is_version_conflict
                            and version_refresh_count < MAX_VERSION_REFRESH):
                        version_refresh_count += 1
                        logger.info("载体版本变动，重读 ossMd5 后重试 detailId=%s（第 %d/%d 轮）",
                                    detail_id, version_refresh_count, MAX_VERSION_REFRESH)
                        time.sleep(1.2)
                        fresh, _fresh_block, fresh_md5 = _carrier_snapshot(
                            client, detail_id, shop_id, site)
                        if not fresh_md5:
                            raise
                        oss_md5 = fresh_md5
                        continue
                    raise
            if verify_readback:
                mismatched = _readback_mismatches(
                    client, detail_id, shop_id, body, payload,
                    strict=strict_readback)
                if mismatched:
                    logger.warning(
                        "载体覆盖后读回不一致 detailId=%s 目标标题=%r 差异=%s",
                        detail_id, str(payload.get("title") or "")[:40], mismatched)
                    failures.append(
                        f"{detail_id}: 保存后读回不一致（{', '.join(mismatched)}）")
                    if progress:
                        progress({"stage": "verify_failed", "detailId": detail_id,
                                  "verified": len(saved), "failed": len(failures)})
                    continue
            saved.append(detail_id)
            saved_sources.append(index)
            if progress:
                progress({"stage": "verified" if verify_readback else "saved",
                          "detailId": detail_id,
                          "verified" if verify_readback else "saved": len(saved),
                          "failed": len(failures)})
        except (MiaoshouError, ValueError, errors.AppError) as exc:
            failures.append(f"{detail_id}: {str(exc)[:90]}")
            uncertain = isinstance(exc, MiaoshouError) and (
                exc.kind in {"timeout", "unknown", "unreachable"}
                or (exc.status is not None and exc.status >= 500))
            failure_details.append({
                "detailId": str(detail_id),
                "certain": not uncertain,
                "reason": str(exc)[:200],
            })
            if progress:
                progress({"stage": "verify_failed", "detailId": detail_id,
                          "verified": len(saved), "failed": len(failures)})
    return {"saved": saved, "savedSources": saved_sources, "failures": failures,
            "failureDetails": failure_details,
            "priceAdjustments": price_adjustments,
            "warehouseId": warehouse_id}
def collect_and_fill_carriers(db: Session, client: MiaoshouClient, *,
                              payloads: Iterable[Mapping[str, Any]], shop_id: int,
                              progress: Callable[[dict[str, Any]], None] | None = None,
                              verify_readback: bool = False,
                              strict_readback: bool = False,
                              category_trees: dict[str, Mapping[str, Any] | bool] | None = None,
                              reuse_carriers: Mapping[int, int] | None = None,
                              should_pause: Callable[[], bool] | None = None,
                              ) -> dict[str, Any]:
    payload_list = list(payloads)
    reuse = {int(k): int(v) for k, v in (reuse_carriers or {}).items()
             if int(k) < len(payload_list)}
    if not payload_list:
        raise CarrierError("需要至少 1 个成品商品", required=1)
    from services.warehouse_cache import cached_warehouse_id
    warehouse_id = cached_warehouse_id(client, shop_id)
    if progress:
        progress({"stage": "warehouse", "shopId": shop_id,
                  "warehouseId": warehouse_id})
    READY_BUFFER = 3
    ready: queue.Queue[tuple[int, int] | None] = queue.Queue(maxsize=READY_BUFFER)
    producer_errors: list[Exception] = []
    progress_lock = threading.Lock()
    carrier_index = 0
    _reuse_slots: set[int] = {int(k) for k in (reuse or {})}
    def report(event: dict[str, Any]) -> None:
        if progress:
            with progress_lock:
                progress(event)
    pause_event = threading.Event()
    def pause_requested() -> bool:
        if should_pause is None:
            return False
        if pause_event.is_set():
            return True
        try:
            if should_pause():
                pause_event.set()
                return True
        except Exception:  # noqa: BLE001 - 读标志失败不能拖垮认领
            logger.warning("读取暂停标志失败，按未暂停处理", exc_info=True)
        return False
    def publish_carrier(detail_id: int) -> None:
        nonlocal carrier_index
        while carrier_index in _reuse_slots:
            carrier_index += 1
        index = carrier_index
        carrier_index += 1
        ready.put((index, detail_id))
        if pause_requested():
            raise CarrierPaused()
    reuse_indexes = set(reuse)
    while carrier_index < len(payload_list) and carrier_index in reuse_indexes:
        carrier_index += 1
    def create() -> None:
        try:
            for idx in sorted(reuse):
                ready.put((int(idx), int(reuse[idx])))
                if progress:
                    progress({"stage": "carrier_reused", "sourceIndex": idx,
                              "detailId": str(reuse[idx]),
                              "total": len(payload_list),
                              "created": len(reuse)})
            _preferred = source_link.source_urls_of(payload_list)
            missing = len(payload_list) - len(reuse_indexes)
            if missing <= 0:
                return
            collect_carriers(db, client, count=missing,
                             progress=report, on_carrier=publish_carrier,
                             preferred_urls=_preferred,
                             **({"should_stop": pause_requested} if should_pause else {}))
        except CarrierPaused:
            producer_errors.append(CarrierPaused())
        except Exception as exc:
            producer_errors.append(exc)
        finally:
            ready.put(None)
    producer = threading.Thread(target=create, name="carrier-producer", daemon=True)
    producer.start()
    saved: list[int] = []
    saved_sources: list[int] = []
    failed_sources: list[int] = []
    failures: list[str] = []
    failure_details: list[dict[str, Any]] = []
    price_adjustments: list[dict[str, Any]] = []
    created: list[int] = []
    paused = False
    if category_trees is None:
        category_trees = {}
    while True:
        item = ready.get()
        if item is None:
            break
        index, detail_id = item
        created.append(detail_id)
        report({"stage": "carrier_created", "sourceIndex": index,
                "detailId": str(detail_id), "total": len(payload_list),
                "created": len(created)})
        if paused or pause_requested():
            paused = True
            continue
        def report_item_progress(event: dict[str, Any], *,
                                 source_index: int = index) -> None:
            report({
                **event,
                "sourceIndex": source_index,
                "processed": len(saved) + len(failed_sources),
                "total": len(payload_list),
                "verified": len(saved),
                "failed": len(failed_sources),
                "created": len(created),
            })
        result: dict[str, Any] | None = None
        fatal: Exception | None = None
        for fill_attempt in range(CARRIER_ITEM_RETRY_ROUNDS + 1):
            try:
                result = fill_carriers(
                    client, [detail_id], [payload_list[index]], shop_id=shop_id,
                    progress=report_item_progress, verify_readback=verify_readback,
                    strict_readback=strict_readback,
                    warehouse_id=warehouse_id,
                    category_trees=category_trees)
                fatal = None
            except Exception as exc:
                result = None
                fatal = exc
            if result is not None and result["saved"]:
                break
            if fill_attempt >= CARRIER_ITEM_RETRY_ROUNDS:
                break
            if not _fill_attempt_retryable(result, fatal):
                break
            if paused or pause_requested():
                paused = True
                break
            pause = _retry_pause_seconds(client)
            report({
                "stage": "fill_retry",
                "sourceIndex": index,
                "detailId": str(detail_id),
                "attempt": fill_attempt + 1,
                "rounds": CARRIER_ITEM_RETRY_ROUNDS,
                "processed": len(saved) + len(failed_sources),
                "total": len(payload_list),
                "verified": len(saved),
                "failed": len(failed_sources),
                "created": len(created),
                "reason": f"妙手接口不稳定，等 {pause:.0f} 秒后重试这一件",
            })
            if _sleep_unless_paused(pause, pause_requested):
                paused = True
                break
        if paused and (result is None or not result["saved"]):
            continue
        if result is None:
            exc = fatal or CarrierError("载体写入失败")
            failed_sources.append(index)
            reason = str(exc)[:200]
            failures.append(f"{detail_id}: {reason[:90]}")
            certain = isinstance(exc, (CarrierError, ValueError, errors.AppError))
            if isinstance(exc, MiaoshouError):
                certain = (exc.kind not in {"timeout", "unknown", "unreachable"}
                           and not (exc.status is not None and exc.status >= 500))
            failure_details.append({"sourceIndex": index, "detailId": str(detail_id),
                                   "certain": certain,
                                   "reason": reason})
            report({
                "stage": "verify_failed",
                "sourceIndex": index,
                "processed": len(saved) + len(failed_sources),
                "total": len(payload_list),
                "verified": len(saved),
                "failed": len(failed_sources),
                "detailId": str(detail_id),
                "message": reason,
            })
            continue
        saved.extend(result["saved"])
        if result["saved"]:
            saved_sources.append(index)
        else:
            failed_sources.append(index)
        price_adjustments.extend(
            {**item, "sourceIndex": index}
            for item in result.get("priceAdjustments") or [])
        failures.extend(result["failures"])
        for failure in result.get("failureDetails") or []:
            failure_details.append({**failure, "sourceIndex": index})
        report({
            "stage": ("verified" if verify_readback else "saved")
            if result["saved"] else "verify_failed",
            "sourceIndex": index,
            "processed": len(saved) + len(failed_sources),
            "total": len(payload_list),
            "verified" if verify_readback else "saved": len(saved),
            "failed": len(failed_sources),
            "detailId": str(detail_id),
            "message": "" if result["saved"] else (
                str((result.get("failures") or ["载体写入失败"])[0])[:200]),
        })
    producer.join()
    paused = paused or pause_requested()
    if producer_errors:
        exc = producer_errors[0]
        if not isinstance(exc, CarrierPaused):
            if isinstance(exc, CarrierError) and (exc.details or {}).get("permanent"):
                raise exc
            if isinstance(exc, CarrierError):
                message = str(exc)
                technical = str((exc.details or {}).get("upstream") or "")[:200]
            else:
                message = _upstream_failure_hint(exc) if isinstance(exc, MiaoshouError) \
                    else str(exc)[:120]
                technical = str(exc)[:200]
            failures.append(message)
            failure_details.append({"sourceIndex": len(created), "certain": False,
                                    "reason": message, "upstream": technical})
    if paused:
        return {"carriers": created, "saved": saved, "savedSources": saved_sources,
                "failedSources": failed_sources, "failures": failures,
                "failureDetails": failure_details,
                "priceAdjustments": price_adjustments,
                "warehouseId": warehouse_id, "paused": True}
    if len(created) < len(payload_list) and not producer_errors:
        failures.append(
            f"妙手只建出 {len(created)} 个空草稿，这批要 {len(payload_list)} 个；"
            "请稍后重试未建成的部分")
        for index in range(len(created), len(payload_list)):
            failure_details.append({
                "sourceIndex": index, "certain": False,
                "reason": "妙手没建出对应的空草稿，结果需要核对"})
    failed_sources.extend(index for index in range(len(created), len(payload_list)))
    return {"carriers": created, "saved": saved, "savedSources": saved_sources,
            "failedSources": failed_sources, "failures": failures,
            "failureDetails": failure_details,
            "priceAdjustments": price_adjustments,
            "warehouseId": warehouse_id, "paused": False}
