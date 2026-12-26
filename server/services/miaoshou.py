from __future__ import annotations  # noqa: I001
import hashlib
import hmac
import json
import os
import threading
import time
from collections.abc import Mapping
from typing import Any
import httpx
from core.config import get_settings
from core.constants import (
    BREAKER_COOLDOWN_SECONDS,
    BREAKER_FAIL_THRESHOLD,
    GATEWAY_COOLDOWN_MAX_SECONDS,
    GATEWAY_COOLDOWN_SECONDS,
    GATEWAY_FAIL_THRESHOLD,
    GATEWAY_RETRIES,
    GATEWAY_RETRY_BACKOFF,
    GATEWAY_RETRY_BACKOFF_MAX_SECONDS,
    MIAOSHOU_COLLECT_PAGE_SIZE,
    MIAOSHOU_SHOP_PAGE_SIZE,
    PUBLISH_MAX_ITEMS,
    UPSTREAM_PACE_MAX_SECONDS,
    UPSTREAM_PACE_MIN_SECONDS,
    UPSTREAM_PACE_SECONDS,
    UPSTREAM_RATE_LIMIT_BACKOFF,
    UPSTREAM_RATE_LIMIT_RETRIES,
)
SHOP_LIST_PATH = "/open/v1/product/shop/shop/get_shop_list"
COLLECT_BOX_BASE = "/open/v1/product/collect_box/tiktok/collect_box/"
PUBLISH_PATH = COLLECT_BOX_BASE + "save_move_collect_task"
PUBLISH_RECORDS_PATH = "/open/v1/product/collect_box/tiktok/move_collect/search_move_collect_list"
COMMON_BOX_BASE = "/open/v1/product/common_collect_box/common_collect_box/"
PRICE_TEMPLATE_BASE = "/open/v1/product/collect_box/tiktok/price_template/"
MATCH_CATEGORY_PATH = COLLECT_BOX_BASE + "ai_match_cid_by_shop_ids"
SUPPORTED_TARGET_LANGUAGES = {"zh", "zh-tw", "en", "ms", "th", "vi", "id"}
class MiaoshouError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", payload: Any = None,
                 status: int | None = None, kind: str = "error") -> None:
        super().__init__(message)
        self.code = code
        self.payload = payload
        self.status = status
        self.kind = kind
def generate_sign(app_secret: str, path: str, timestamp: int, app_key: str, body_json: str) -> str:
    content = f"{app_secret}{path}{timestamp}{app_key}{body_json}{app_secret}"
    return hmac.new(app_secret.encode("utf-8"), content.encode("utf-8"), hashlib.sha256).hexdigest()
class Pacer:
    def __init__(self, interval: float = UPSTREAM_PACE_SECONDS) -> None:
        self.interval = interval
        self._lock = threading.Lock()
        self._last = 0.0
        self._ok_streak = 0
    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delta = now - self._last
            if delta < self.interval:
                time.sleep(self.interval - delta)
            self._last = time.monotonic()
    def penalize(self) -> None:
        with self._lock:
            self._ok_streak = 0
            if self.interval < UPSTREAM_PACE_MAX_SECONDS:
                self.interval = min(UPSTREAM_PACE_MAX_SECONDS,
                                    self.interval + 0.1)
    def reward(self) -> None:
        with self._lock:
            self._ok_streak += 1
            if (self._ok_streak >= 50
                    and self.interval > UPSTREAM_PACE_MIN_SECONDS):
                self._ok_streak = 0
                self.interval = max(UPSTREAM_PACE_MIN_SECONDS,
                                    self.interval - 0.05)
_PACERS: dict[str, Pacer] = {}
_PACER_LOCK = threading.Lock()
def pacer_for(key: str) -> Pacer:
    with _PACER_LOCK:
        pacer = _PACERS.get(key)
        if pacer is None:
            pacer = Pacer()
            _PACERS[key] = pacer
        return pacer
class UpstreamBreaker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0
        self._gateway_failures = 0
        self._gateway_open_until = 0.0
        self._gateway_streak = 0
    def allow(self) -> bool:
        with self._lock:
            if self._gateway_open_until > 0:
                if time.monotonic() < self._gateway_open_until:
                    return False
                self._gateway_open_until = 0.0
                self._gateway_failures = GATEWAY_FAIL_THRESHOLD - 1
            if self._open_until <= 0:
                return True
            if time.monotonic() >= self._open_until:
                self._open_until = 0.0
                self._failures = BREAKER_FAIL_THRESHOLD - 1
                return True
            return False
    def record_transport_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0
    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0
            self._gateway_failures = 0
            self._gateway_open_until = 0.0
            self._gateway_streak = 0
    def record_transport_failure(self) -> bool:
        with self._lock:
            self._failures += 1
            if self._failures >= BREAKER_FAIL_THRESHOLD and self._open_until <= 0:
                self._open_until = time.monotonic() + BREAKER_COOLDOWN_SECONDS
                return True
            return False
    def record_gateway_failure(self) -> bool:
        with self._lock:
            self._gateway_failures += 1
            if (self._gateway_failures < GATEWAY_FAIL_THRESHOLD
                    or self._gateway_open_until > 0):
                return False
            cooldown = min(GATEWAY_COOLDOWN_MAX_SECONDS,
                           GATEWAY_COOLDOWN_SECONDS * (2 ** self._gateway_streak))
            self._gateway_streak = min(self._gateway_streak + 1, 4)
            self._gateway_open_until = time.monotonic() + cooldown
            return True
    def gateway_open_for(self) -> int:
        with self._lock:
            if self._gateway_open_until <= 0:
                return 0
            return max(0, int(round(self._gateway_open_until - time.monotonic())))
    def in_gateway_cooldown(self) -> bool:
        with self._lock:
            return self._gateway_open_until > 0
    def retry_after(self) -> int:
        with self._lock:
            candidates = [value for value in (self._open_until,
                                              self._gateway_open_until)
                          if value > 0]
            if not candidates:
                return 0
            return max(0, int(round(max(candidates) - time.monotonic())))
    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0
            self._gateway_failures = 0
            self._gateway_open_until = 0.0
            self._gateway_streak = 0
_BREAKERS: dict[str, UpstreamBreaker] = {}
_BREAKER_LOCK = threading.Lock()
def breaker_for(key: str) -> UpstreamBreaker:
    with _BREAKER_LOCK:
        breaker = _BREAKERS.get(key)
        if breaker is None:
            breaker = UpstreamBreaker()
            _BREAKERS[key] = breaker
        return breaker
def system_proxy() -> str | None:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    if os.name != "nt":
        return None
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except (OSError, ImportError, FileNotFoundError):
        return None
    server = str(server or "").strip()
    if not server:
        return None
    if "=" in server:
        parts = dict(
            item.split("=", 1) for item in server.split(";") if "=" in item
        )
        server = (parts.get("https") or parts.get("http") or "").strip()
    if not server:
        return None
    if "://" not in server:
        server = "http://" + server
    return server
class MiaoshouClient:
    def __init__(self, app_key: str, app_secret: str, *, base: str | None = None,
                 pace: bool = True) -> None:
        self.app_key = app_key
        self.app_secret = app_secret
        self.base = (base or get_settings().miaoshou_base).rstrip("/")
        self.timeout = get_settings().request_timeout
        self.proxy = system_proxy()
        self._client = httpx.Client(
            timeout=httpx.Timeout(self.timeout, connect=min(self.timeout, 30.0)),
            proxy=self.proxy, trust_env=True)
        self._pacer = pacer_for(f"{self.base}|{app_key}") if pace else None
        self._breaker = breaker_for(f"{self.base}|{app_key}")
    def close(self) -> None:
        self._client.close()
    def __enter__(self) -> MiaoshouClient:
        return self
    def __exit__(self, *_exc: object) -> None:
        self.close()
    def _post_once(self, path: str, body: Mapping[str, Any] | None) -> dict[str, Any]:
        if not self._breaker.allow():
            wait = self._breaker.retry_after()
            gateway = self._breaker.in_gateway_cooldown()
            raise MiaoshouError(
                f"妙手{'网关抖动' if gateway else '连续连不上'}，已暂停请求"
                f"（约 {wait} 秒后自动重试）",
                code="upstream_gateway_pause" if gateway else "upstream_unreachable",
                kind="unreachable")
        payload = {k: v for k, v in (body or {}).items() if v is not None}
        body_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        timestamp = int(time.time())
        headers = {
            "Content-Type": "application/json",
            "x-app-key": self.app_key,
            "x-timestamp": str(timestamp),
            "x-sign": generate_sign(self.app_secret, path, timestamp, self.app_key, body_json),
        }
        if self._pacer is not None:
            self._pacer.wait()
        try:
            response = self._client.post(self.base + path, content=body_json.encode("utf-8"),
                                         headers=headers)
        except httpx.TimeoutException:
            self._breaker.record_transport_failure()
            raise MiaoshouError("妙手接口超时", kind="timeout") from None
        except httpx.HTTPError as exc:
            self._breaker.record_transport_failure()
            _name = type(exc).__name__
            _kind = "unreachable" if "Connect" in _name else "unknown"
            raise MiaoshouError(f"请求妙手接口失败：{_name}", kind=_kind) from None
        raw = response.content
        self._breaker.record_transport_success()
        if response.status_code == 401:
            raise MiaoshouError("妙手拒绝了凭据（AppKey / AppSecret 不正确或已停用）",
                                code="invalid_app_key", status=401, kind="error")
        if response.status_code >= 400:
            code, message = "", f"妙手返回 HTTP {response.status_code}"
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
                if isinstance(data, dict):
                    code = str(data.get("code") or "")
                    message = str(data.get("message") or data.get("msg") or message)
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
            kind = "unknown" if response.status_code >= 500 else "error"
            if _is_transient_gateway(message) or response.status_code >= 500:
                self._breaker.record_gateway_failure()
            raise MiaoshouError(f"妙手接口失败：{message}", code=code,
                                status=response.status_code, kind=kind)
        if not raw:
            raise MiaoshouError("妙手接口返回空响应", kind="error")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MiaoshouError("妙手接口返回的不是 JSON", kind="error") from None
        if not isinstance(data, dict):
            raise MiaoshouError("妙手接口返回结构异常", kind="error")
        code = str(data.get("code", ""))
        result_flag = str(data.get("result", "")).lower()
        if result_flag not in {"success", "ok"} and code not in {"0", "200", "success", ""}:
            message = str(data.get("message") or data.get("msg") or "妙手接口返回失败")
            if _is_rate_limit(code, message):
                kind = "rate_limit"
            elif _is_transient_gateway(message):
                kind = "gateway"
                self._breaker.record_gateway_failure()
            else:
                kind = "error"
            raise MiaoshouError(f"妙手接口失败 [{code}]：{message}", code=code,
                                payload=data, kind=kind)
        self._breaker.record_success()
        return data
    def post(self, path: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        last: MiaoshouError | None = None
        gateway_attempt = 0
        for attempt in range(UPSTREAM_RATE_LIMIT_RETRIES):
            try:
                data = self._post_once(path, body)
                if self._pacer is not None:
                    self._pacer.reward()
                return data
            except MiaoshouError as exc:
                if exc.kind == "rate_limit":
                    if self._pacer is not None:
                        self._pacer.penalize()
                    last = exc
                    time.sleep(UPSTREAM_RATE_LIMIT_BACKOFF * (attempt + 1))
                    continue
                if exc.kind == "gateway" and gateway_attempt < GATEWAY_RETRIES:
                    gateway_attempt += 1
                    last = exc
                    time.sleep(min(GATEWAY_RETRY_BACKOFF * (2 ** (gateway_attempt - 1)),
                                   GATEWAY_RETRY_BACKOFF_MAX_SECONDS))
                    continue
                raise
        assert last is not None
        raise last
    def shop_list(self, *, site: str | None = None, page_no: int = 1,
                  page_size: int = MIAOSHOU_SHOP_PAGE_SIZE) -> dict[str, Any]:
        body: dict[str, Any] = {"platform": "tiktok", "pageNo": page_no, "pageSize": page_size}
        if site:
            body["site"] = site.upper()
        return self.post(SHOP_LIST_PATH, body)
    def collect_box_list(self, *, status: str | None = "notPublished",
                         keyword: str = "", page_no: int = 1,
                         page_size: int = MIAOSHOU_COLLECT_PAGE_SIZE) -> dict[str, Any]:
        body: dict[str, Any] = {"pageNo": page_no, "pageSize": page_size,
                                "filter": {"sourceItemIdKeyword": keyword or ""}}
        if status and status != "all":
            body["filter"]["status"] = status
        return self.post(COLLECT_BOX_BASE + "search_collect_box_detail_list", body)
    def shop_detail(self, detail_id: str | int, shop_id: str | int) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_shop_collect_item_info",
                         {"detailId": int(detail_id), "shopId": int(shop_id)})
    def site_detail(self, detail_id: str | int, site: str) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_site_collect_item_info",
                         {"detailId": int(detail_id), "site": site.upper()})
    def save_shop(self, detail_id: str | int, shop_id: str | int, oss_md5: str,
                  item: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(item)
        if payload.get("sizeChart") in (None, ""):
            payload.pop("sizeChart", None)
            payload.pop("sizeChartType", None)
        if not payload.get("deliveryOptionSetType"):
            payload["deliveryOptionSetType"] = "default"
        return self.post(COLLECT_BOX_BASE + "save_shop_collect_item_info", {
            "ossMd5": oss_md5,
            "detailId": int(detail_id),
            "shopId": int(shop_id),
            "shopCollectItemInfo": payload,
        })
    def claim_to_shop(self, detail_ids: list[int], shop_ids: list[int]) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "claim_to_shop",
                         {"detailIds": list(detail_ids), "shopIds": list(shop_ids)})
    def delete_collect_box(self, detail_ids: list[int]) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "delete_collect_box_detail",
                         {"detailIds": list(detail_ids)})
    def category_tree(self, site: str = "MY") -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_category_tree_by_site", {"site": site.upper()})
    def translate_collect_item(self, item: Mapping[str, Any], *, source_language: str = "auto",
                               target_language: str = "ms",
                               translate_sku_item_num: bool = False,
                               translate_sku_property: bool = True) -> dict[str, Any]:
        if source_language not in ({"auto"} | SUPPORTED_TARGET_LANGUAGES):
            raise MiaoshouError("源语言不受支持", kind="error")
        if target_language not in SUPPORTED_TARGET_LANGUAGES:
            raise MiaoshouError(f"目标语言不受支持：{target_language}", kind="error")
        return self.post(COLLECT_BOX_BASE + "translate_collect_item_info", {
            "sourceLanguage": source_language,
            "targetLanguage": target_language,
            "collectItemInfo": dict(item),
            "isTranslateSkuItemNum": int(translate_sku_item_num),
            "isTranslateSkuProperty": int(translate_sku_property),
        })
    def warehouse_list(self, shop_ids: list[int]) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_shop_warehouse_list",
                         {"shopIds": [int(s) for s in shop_ids]})
    def brand_list(self, shop_id: str | int) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_brand_list", {"shopId": int(shop_id)})
    def manufacturer_list(self, shop_id: str | int, refresh: int = 0) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_manufacturer_list",
                         {"shopId": int(shop_id), "refresh": int(refresh)})
    def responsible_person_list(self, shop_id: str | int,
                               refresh: int = 0) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_responsible_person_list",
                         {"shopId": int(shop_id), "refresh": int(refresh)})
    def category_metadata(self, site: str, cid: str | int,
                          shop_ids: list[int]) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_category_metadata",
                         {"site": site.upper(), "cid": int(cid),
                          "shopIds": [int(s) for s in shop_ids]})
    def match_category(self, detail_id: str | int,
                       shop_ids: list[int]) -> dict[str, Any]:
        wanted = [int(s) for s in shop_ids]
        if not wanted or len(wanted) > 3:
            raise MiaoshouError("类目匹配需要 1 到 3 个店铺", kind="error")
        return self.post(MATCH_CATEGORY_PATH, {
            "collectBoxDetailId": int(detail_id),
            "shopIds": wanted,
        })
    def fetch_items(self, links: list[str]) -> dict[str, Any]:
        cleaned = [str(link).strip() for link in links if str(link).strip()]
        if not cleaned:
            raise MiaoshouError("采集链接不能为空", kind="error")
        if len(cleaned) > 50:
            raise MiaoshouError("一次最多采集 50 个链接", kind="error")
        return self.post(COMMON_BOX_BASE + "fetch_item", {"collectLinks": cleaned})
    def common_box_list(self, *, page_no: int = 1, page_size: int = 20, tab: str = "",
                        source_item_keyword: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {"pageNo": page_no, "pageSize": page_size}
        wanted = {key: value for key, value in
                  (("tabPaneName", tab), ("sourceItemIdKeyword", source_item_keyword)) if value}
        if wanted:
            body["filter"] = wanted
        return self.post(COMMON_BOX_BASE + "get_common_collect_box_list", body)
    def common_box_detail(self, common_detail_id: int | str) -> dict[str, Any]:
        return self.post(COMMON_BOX_BASE + "get_common_collect_box_detail",
                         {"commonCollectBoxDetailId": int(common_detail_id)})
    def add_common_box_detail(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.post(COMMON_BOX_BASE + "add_common_collect_box_detail",
                         dict(payload))
    def edit_common_box_detail(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.post(COMMON_BOX_BASE + "edit_common_collect_box_detail",
                         dict(payload))
    def batch_delete_common_box_detail(self, detail_ids: list[int]) -> dict[str, Any]:
        return self.post(COMMON_BOX_BASE + "batch_delete_common_collect_box_detail",
                         {"commonCollectBoxDetailIds": [int(x) for x in detail_ids]})
    def fetch_item_to_common_box(self, collect_links: list[str]) -> dict[str, Any]:
        links = [str(x) for x in collect_links if str(x).strip()][:50]
        if not links:
            raise MiaoshouError("请提供货源链接", kind="error")
        return self.post(COMMON_BOX_BASE + "fetch_item", {"collectLinks": links})
    def claim_common_to_platform(self, items: list[tuple[int, str, int]]) -> dict[str, Any]:
        if not items:
            raise MiaoshouError("请指定要认领的商品", kind="error")
        if len(items) > 100:
            raise MiaoshouError("一次最多认领 100 个商品", kind="error")
        payload = []
        for common_id, platform, copies in items:
            count = int(copies)
            if count < 1:
                raise MiaoshouError("复制数量至少为 1", kind="error")
            payload.append({"detailId": int(common_id),
                            "platform": str(platform or "tiktok"),
                            "serialNumber": count})
        return self.post(COMMON_BOX_BASE + "claimed",
                         {"detailSerialNumberPlatformList": payload})
    def publish_items(self, detail_ids: list[int], shop_ids: list[int]) -> dict[str, Any]:
        if not detail_ids:
            raise MiaoshouError("发布需要至少一个 detailId", kind="error")
        if not shop_ids:
            raise MiaoshouError("发布需要至少一个 shopId", kind="error")
        if len(detail_ids) > PUBLISH_MAX_ITEMS:
            raise MiaoshouError(
                f"一次最多发布 {PUBLISH_MAX_ITEMS} 个商品，当前 {len(detail_ids)} 个",
                kind="error")
        return self.post(PUBLISH_PATH, {"detailIds": list(detail_ids),
                                        "shopIds": [int(s) for s in shop_ids]})
    def publish_records(self, *, page_no: int = 1, page_size: int = 20,
                        status: str | None = None, item_id: str | None = None,
                        source_item_id: str | None = None) -> dict[str, Any]:
        if not isinstance(page_no, int) or page_no < 1:
            raise MiaoshouError("pageNo 必须是不小于 1 的整数", kind="error")
        if not isinstance(page_size, int) or not 1 <= page_size <= 20:
            raise MiaoshouError("pageSize 必须是 1 到 20 的整数", kind="error")
        body: dict[str, Any] = {"pageNo": page_no, "pageSize": page_size}
        wanted = {key: value for key, value in
                  (("status", status), ("itemId", item_id), ("sourceItemId", source_item_id))
                  if value not in (None, "")}
        if wanted:
            body["filter"] = wanted
        return self.post(PUBLISH_RECORDS_PATH, body)
    def price_templates(self, *, site: str = "MY", name: str = "", page_no: int = 1,
                        page_size: int = 20) -> dict[str, Any]:
        if page_no < 1 or not 1 <= page_size <= 20:
            raise MiaoshouError("定价模板分页参数无效", kind="error")
        body: dict[str, Any] = {"site": site.upper(), "pageNo": page_no, "pageSize": page_size}
        if name:
            body["name"] = name
        return self.post(PRICE_TEMPLATE_BASE + "get_price_template_list", body)
    def price_site_defaults(self) -> dict[str, Any]:
        return self.post(PRICE_TEMPLATE_BASE + "get_site_default_setting", {})
    def brand_list_page(self, shop_id: str | int, *, page_token: str = "",
                        page_size: int = 100, name: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {"shopId": int(shop_id)}
        if page_token:
            body["pageToken"] = page_token
        if page_size != 100:
            body["pageSize"] = int(page_size)
        if name:
            body["name"] = name
        response = self.post(COLLECT_BOX_BASE + "get_brand_list", body)
        data = response.get("data") if isinstance(response, dict) else None
        data = data if isinstance(data, dict) else {}
        rows = data.get("brandList") or []
        token = data.get("nextPageToken") or ""
        total = data.get("totalCount")
        return {
            "items": rows if isinstance(rows, list) else [],
            "nextPageToken": str(token) if token else "",
            "totalCount": total if isinstance(total, int) else None,
        }
    def brand_list_all(self, shop_id: str | int, *, max_pages: int = 20,
                       name: str = "") -> dict[str, Any]:
        if max_pages < 1:
            raise MiaoshouError("max_pages 必须是不小于 1 的整数", kind="error")
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        token = ""
        pages = 0
        total: int | None = None
        truncated = False
        error = ""
        while True:
            if pages >= max_pages:
                truncated = True
                break
            try:
                page = self.brand_list_page(shop_id, page_token=token, name=name)
            except Exception as exc:  # noqa: BLE001
                if pages == 0:
                    raise
                error = f"{type(exc).__name__}: {exc}"
                truncated = True
                break
            pages += 1
            if total is None:
                total = page.get("totalCount")
            for row in page.get("items") or []:
                if not isinstance(row, dict):
                    continue
                key = str(row.get("brandId") or "").strip()
                if key:
                    if key in seen:
                        continue
                    seen.add(key)
                items.append(row)
            token = str(page.get("nextPageToken") or "")
            if not token:
                break
        return {
            "items": items,
            "pages": pages,
            "truncated": truncated,
            "totalCount": total,
            "nextPageToken": token,
            "error": error,
        }
def _is_rate_limit(code: str, message: str) -> bool:
    text = f"{code} {message}".lower()
    return ("ratelimit" in text or "rate_limit" in text
            or "rate limit" in text or "qps" in text
            or "频率" in message or "限流" in message or "too many" in text
            or "太频繁" in message or "过于频繁" in message
            or "frequent" in text or "throttl" in text)
def _is_transient_gateway(message: str) -> bool:
    text = str(message or "")
    return any(marker in text for marker in (
        "下游服务响应超时", "下游服务繁忙", "下游服务超时",
        "系统繁忙", "服务暂不可用", "gateway timeout"));  # noqa: E703
