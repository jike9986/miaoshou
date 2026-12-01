"""妙手开放平台客户端（httpx 版）。

签名规则（与旧 miaoshou_client.generate_sign 完全一致，不可改）：

    content = appSecret + path + timestamp + appKey + bodyJson + appSecret
    sign    = hex(hmac_sha256(key=appSecret, msg=content))

请求头：x-app-key / x-timestamp / x-sign。

同账号请求必须经过 `Pacer`（默认 1.5s 间隔）：实测 1.0s 会触发
`accountApiQpsRateLimit`，1.5s 不触发。不同账号可并行。
"""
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
# 老版 :23：AI 类目匹配（ai_match_cid_by_shop_ids）。放在模块级常量区，
# 与其余 path 常量并排，避免散落在类体里被别的 agent 的改动冲掉。
MATCH_CATEGORY_PATH = COLLECT_BOX_BASE + "ai_match_cid_by_shop_ids"

SUPPORTED_TARGET_LANGUAGES = {"zh", "zh-tw", "en", "ms", "th", "vi", "id"}


class MiaoshouError(RuntimeError):
    """上游或传输错误。消息里不含凭据。"""

    def __init__(self, message: str, *, code: str = "", payload: Any = None,
                 status: int | None = None, kind: str = "error") -> None:
        super().__init__(message)
        self.code = code
        self.payload = payload
        self.status = status
        # error / rate_limit / timeout / unknown
        self.kind = kind


def generate_sign(app_secret: str, path: str, timestamp: int, app_key: str, body_json: str) -> str:
    """HMAC-SHA256 签名，与旧实现逐字节一致。"""
    content = f"{app_secret}{path}{timestamp}{app_key}{body_json}{app_secret}"
    return hmac.new(app_secret.encode("utf-8"), content.encode("utf-8"), hashlib.sha256).hexdigest()


class Pacer:
    """同账号节流：保证两次上游请求之间至少间隔 ``interval`` 秒。

    间隔是自适应的：从 ``UPSTREAM_PACE_SECONDS``(0.90) 起步，撞到妙手的
    accountApiQpsRateLimit 就逐步抬到 ``UPSTREAM_PACE_MAX_SECONDS``(1.5)，
    连续成功后再慢慢降回 ``UPSTREAM_PACE_MIN_SECONDS``(0.55)。

    这样「妙手某天收紧限流」不需要重新发版，客户端会自己收敛到安全值。

    ## 2026-11-20 实测：节流不是「白等」

    关掉节流（interval=0）跑同样 6 条链接：

        有节流  总 6.16s   客户端睡 4.16s   上游 2.00s
        无节流  总 5.46s   客户端睡 0.00s   上游 5.46s

    只快 12%，因为**上游自己慢了 2.7 倍** —— 妙手收到密集请求时在服务端
    排队。客户端不睡就得在等响应时睡，等待只是挪了个地方。

    ## reward() 原来从未生效过（已修）

    `UPSTREAM_PACE_MIN_SECONDS` 原来也是 0.90，等于 MIN == 默认值，
    于是 `interval > MIN` 永远为假 —— 自适应降速从来没跑过。
    一旦被 penalize 抬到 1.5s，要连续成功 1000 次（50 次 × 每次 0.05）
    才能爬回来。现在 MIN 降到 0.55，能正常回落。
    """

    def __init__(self, interval: float = UPSTREAM_PACE_SECONDS) -> None:
        self.interval = interval
        self._lock = threading.Lock()
        self._last = 0.0
        # 连续成功次数够多才尝试把间隔降回下限，避免来回抖动。
        self._ok_streak = 0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delta = now - self._last
            if delta < self.interval:
                time.sleep(self.interval - delta)
            self._last = time.monotonic()

    def penalize(self) -> None:
        """撞到限流：把间隔抬高（上限 UPSTREAM_PACE_MAX_SECONDS）。"""
        with self._lock:
            self._ok_streak = 0
            if self.interval < UPSTREAM_PACE_MAX_SECONDS:
                self.interval = min(UPSTREAM_PACE_MAX_SECONDS,
                                    self.interval + 0.1)

    def reward(self) -> None:
        """连续成功：攒够 50 次就把间隔降 0.05，逐步回到下限。"""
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
    """按账号（appKey）取节流器；同账号共享，不同账号并行。"""
    with _PACER_LOCK:
        pacer = _PACERS.get(key)
        if pacer is None:
            pacer = Pacer()
            _PACERS[key] = pacer
        return pacer


# --- 连通性熔断 -------------------------------------------------------------
# 上游不可达时 httpx 每次都要等满 request_timeout（30s），用户点一下「采集箱」
# 就得干等十几秒才看到错误 —— 老版没这么慢，因为失败之后不该反复白等。
# 这里按账号记连续的网络类失败：连续 FAIL_THRESHOLD 次后进入 OPEN 状态，
# 在 COOLDOWN 秒内直接快速失败（毫秒级），冷却结束放一个探针请求过去试通。
# 只对「连不上/超时」这类传输错误计数；业务错误（凭据错、参数错）不计。
#
# 阈值与冷却时长统一放在 core/constants.py：GATEWAY_* 那组是网关抖动的，
# 这里两个是传输层的。两套计数互不干扰 —— 传输层管「连不上」，
# 网关那套管「连上了但妙手内部超时」。
#
# 网关抖动为什么不跟传输失败共用一个计数（2026-11-19 实测）：
#   那次妙手网关抖了约 3 分钟，响应是 200 + result=fail。旧代码拿到响应就
#   record_success() 把计数清零，熔断器全程没动作，每件商品各自重试 3 次
#   （累计等 7.2s）后失败，50 件全废。传输层熔断管不到这一层。
# 现在单独记：连续 GATEWAY_FAIL_THRESHOLD 次 → 熔断 GATEWAY_COOLDOWN_SECONDS 秒，
# 冷却时长按连开次数指数退避（30 → 60 → 120 → 240 → 上限 300）。
# 抖动期的请求毫秒级快速失败，由 carrier_service 的件级重试队列排尾重跑。


class UpstreamBreaker:
    """按 key（base|appKey）维护的极简熔断器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0
        # 网关级抖动单独计数：它跟传输失败是两回事，混在一起会让
        # 「网络通、妙手内部超时」这种情况永远触发不了熔断。
        self._gateway_failures = 0
        self._gateway_open_until = 0.0
        # 连续开了几次（每次冷却结束成功一次才算恢复，用来做指数退避）
        self._gateway_streak = 0

    def allow(self) -> bool:
        """是否允许真正发起请求。OPEN 期间返回 False。"""
        with self._lock:
            if self._gateway_open_until > 0:
                if time.monotonic() < self._gateway_open_until:
                    return False
                # 网关冷却结束：放一个探针，保留阈值-1 的计数。
                # 探针再失败立刻重新跳闸，不会放一堆请求同时涌进去。
                self._gateway_open_until = 0.0
                self._gateway_failures = GATEWAY_FAIL_THRESHOLD - 1
            if self._open_until <= 0:
                return True
            if time.monotonic() >= self._open_until:
                # 冷却结束：放一个探针，同时把窗口重新压住，避免并发涌入
                self._open_until = 0.0
                self._failures = BREAKER_FAIL_THRESHOLD - 1
                return True
            return False

    def record_transport_success(self) -> None:
        """只清「连不上」的计数：拿到 HTTP 响应就说明链路是通的。

        跟 record_success() 分开是必须的 —— 只有它会在响应检查之前调用，
        否则「HTTP 200 但 result=fail」会被误当成连通性恢复。
        """
        with self._lock:
            self._failures = 0
            self._open_until = 0.0

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0
            # 只有真成功才把网关抖动的连开计数清掉 —— 探测性放过不能算恢复。
            self._gateway_failures = 0
            self._gateway_open_until = 0.0
            self._gateway_streak = 0

    def record_transport_failure(self) -> bool:
        """记一次传输失败；返回是否刚跳闸。"""
        with self._lock:
            self._failures += 1
            if self._failures >= BREAKER_FAIL_THRESHOLD and self._open_until <= 0:
                self._open_until = time.monotonic() + BREAKER_COOLDOWN_SECONDS
                return True
            return False

    def record_gateway_failure(self) -> bool:
        """记一次网关级抖动（200 + result=fail）；返回是否刚跳闸。

        冷却时长按连开次数指数退避：30 → 60 → 120 → 240 → 上限 300 秒。
        妙手那次抖了约 3 分钟，前两档冷却就能覆盖掉大半，不必让客户端
        每件商品都去撞一次再自己等 7.2 秒。
        """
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
        """网关熔断还要等多少秒（0 = 没开）。"""
        with self._lock:
            if self._gateway_open_until <= 0:
                return 0
            return max(0, int(round(self._gateway_open_until - time.monotonic())))

    def in_gateway_cooldown(self) -> bool:
        with self._lock:
            return self._gateway_open_until > 0

    def retry_after(self) -> int:
        """还要等多少秒才解禁（供错误文案用）。"""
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
    """读 Windows「Internet 选项」里的系统代理。

    为什么必须自己读：httpx/requests 的 ``trust_env`` 只认 HTTP_PROXY /
    HTTPS_PROXY 环境变量，**不读注册表**。而本机（以及大量国内机器）是靠
    代理软件开系统代理上网的，注册表里有 ProxyEnable=1 / ProxyServer=127.0.0.1:7892，
    环境变量却是空的。结果就是：浏览器能开妙手后台，程序连不上，
    DNS 还把域名解析到代理的假 IP（198.18.x.x）导致 TLS 直接 EOF。

    优先环境变量（用户显式指定时以它为准），其次注册表，最后 None（直连）。
    """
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
    # 注册表可能是 "host:port"，也可能是 "http=host:port;https=host:port"
    if "=" in server:
        parts = dict(
            item.split("=", 1) for item in server.split(";") if "=" in item
        )
        server = (parts.get("https") or parts.get("http") or "").strip()
    if not server:
        return None
    if "://" not in server:
        server = "http://" + server
    # 本地回环地址不要走代理，否则自己打自己的后端也会被劫持
    return server


class MiaoshouClient:
    def __init__(self, app_key: str, app_secret: str, *, base: str | None = None,
                 pace: bool = True) -> None:
        self.app_key = app_key
        self.app_secret = app_secret
        self.base = (base or get_settings().miaoshou_base).rstrip("/")
        self.timeout = get_settings().request_timeout
        self.proxy = system_proxy()
        # trust_env=True 让 httpx 认环境变量；系统代理（注册表）由上面显式传进去
        #
        # ## 为什么不用裸 float 做 timeout（2026-12-01）
        #
        # `httpx.Client(timeout=90.0)` 展开成 Timeout(connect=90, read=90,
        # write=90, pool=90) —— 每个阶段各自 90 秒，**没有整体截止时间**。
        # 上游只要每隔几十秒吐一个字节，read 超时就永远不触发，连接可以挂
        # 几十分钟。实测：认领批次 clm_5cc27deca106 卡在 200/267 整整 19 分钟，
        # 线程停在 `do_poll` 等响应，而 `request_timeout` 是 90 秒 —— 看起来
        # 「超时设了却没用」就是这个原因。
        #
        # 现在显式给 Timeout 对象：connect 压到 30 秒（建连本来不该 90 秒），
        # read 保持 90 秒。真正兜住「慢慢吐字节」的是
        # `carrier_service.collect_carriers` 的整体时间预算（见那里的
        # COLLECT_TOTAL_BUDGET_SECONDS）—— httpx 本身没有端到端截止时间，
        # 强行用线程看门狗会破坏连接池状态，不值得。
        self._client = httpx.Client(
            timeout=httpx.Timeout(self.timeout, connect=min(self.timeout, 30.0)),
            proxy=self.proxy, trust_env=True)
        self._pacer = pacer_for(f"{self.base}|{app_key}") if pace else None
        self._breaker = breaker_for(f"{self.base}|{app_key}")

    # --- 生命周期 -----------------------------------------------------------
    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> MiaoshouClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # --- 传输 ---------------------------------------------------------------
    def _post_once(self, path: str, body: Mapping[str, Any] | None) -> dict[str, Any]:
        # 熔断打开时直接快速失败，不要再去等满 request_timeout。
        # 网关抖动也走这条路：抖了就先停手，由调用方稍后重跑，
        # 而不是让每件商品各自白等一轮退避（2026-11-19 实测 50 件全废的成因）。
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
            # Only connection establishment failures are known not to have
            # reached the upstream write handler. Other transport failures may
            # happen after the request body was accepted.
            _kind = "unreachable" if "Connect" in _name else "unknown"
            raise MiaoshouError(f"请求妙手接口失败：{_name}", kind=_kind) from None

        raw = response.content
        # 拿到响应只说明「网络通了」，不等于「妙手处理成功」。
        #
        # 旧代码在这里就 record_success()，于是 HTTP 200 + result=fail
        # （下游服务响应超时）会把网关失败计数一起清零 —— 熔断器永远不动作，
        # 每件商品各自白等 7.2 秒退避后失败。2026-11-19 实测 50 件全废就是这个。
        # 现在只有真正走到最后 return 才算成功。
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
            # A gateway/server error may arrive after an upstream write has
            # already taken effect, so callers must verify before continuing.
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
                # 妙手自己的下游在超时/繁忙：计入网关抖动计数，
                # 连撞几次就把整个账号的请求停一段时间，别每件都去撞。
                kind = "gateway"
                self._breaker.record_gateway_failure()
            else:
                kind = "error"
            raise MiaoshouError(f"妙手接口失败 [{code}]：{message}", code=code,
                                payload=data, kind=kind)
        # 走到这里才是真成功：清传输失败 + 清网关抖动计数
        self._breaker.record_success()
        return data

    def post(self, path: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """带上游重试的调用：限流退避、网关瞬时失败退避。

        读写都走这里。网关失败重试是安全的 —— 它发生在妙手自己的下游处理里，
        不是我们的写请求丢了响应（那种会被标成 kind=unknown，由调用方核对，
        不会在这里自动重放）。

        **网关重试窗口（2026-11-19 修）**：
          原来写的是 `attempt < GATEWAY_RETRIES`（=3），累计只争取到
          1.2 + 2.4 + 3.6 = 7.2 秒。实测那次妙手网关抖了约 3 分钟，
          7.2 秒远不够，于是每件商品都在自己重试耗尽后失败。
          现在退避改成指数（1.5 → 3 → 6 → 12 → 24），最长覆盖约 46 秒；
          更长的抖动由熔断器负责（连续失败就停手，交给件级重试队列稍后重跑）。
        """
        last: MiaoshouError | None = None
        gateway_attempt = 0
        for attempt in range(UPSTREAM_RATE_LIMIT_RETRIES):
            try:
                data = self._post_once(path, body)
                # 连续成功：让 Pacer 有机会把间隔降回下限。
                # 默认下限已经是 0（人为等待是纯浪费），这一步只在之前被 penalize
                # 抬高过间隔时才有意义 —— 限流恢复后自动收敛回最快。
                if self._pacer is not None:
                    self._pacer.reward()
                return data
            except MiaoshouError as exc:
                if exc.kind == "rate_limit":
                    # 撞到限流就抬高节流间隔，避免下一次还撞。
                    # 原来只做退避重试、不调节流器，等于每次都要重新撞一遍。
                    if self._pacer is not None:
                        self._pacer.penalize()
                    last = exc
                    time.sleep(UPSTREAM_RATE_LIMIT_BACKOFF * (attempt + 1))
                    continue
                if exc.kind == "gateway" and gateway_attempt < GATEWAY_RETRIES:
                    # 指数退避：1.5 → 3 → 6 → 12 → 24 秒，累计约 46 秒。
                    # 妙手网关的短线抖动基本都在这之内恢复。
                    gateway_attempt += 1
                    last = exc
                    time.sleep(min(GATEWAY_RETRY_BACKOFF * (2 ** (gateway_attempt - 1)),
                                   GATEWAY_RETRY_BACKOFF_MAX_SECONDS))
                    continue
                raise
        assert last is not None
        raise last

    # --- 店铺 ---------------------------------------------------------------
    def shop_list(self, *, site: str | None = None, page_no: int = 1,
                  page_size: int = MIAOSHOU_SHOP_PAGE_SIZE) -> dict[str, Any]:
        body: dict[str, Any] = {"platform": "tiktok", "pageNo": page_no, "pageSize": page_size}
        if site:
            body["site"] = site.upper()
        return self.post(SHOP_LIST_PATH, body)

    # --- 采集箱 -------------------------------------------------------------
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
        # 读接口不返回 deliveryOptionSetType，翻译接口也会把它丢掉，
        # 但 save_shop_collect_item_info 要求它必须存在、且只接受 "default"。
        # 统一在唯一的保存出口兜底，避免「处理入仓」链路每件都撞
        # 「shopCollectItemInfo.deliveryOptionSetType 必填」。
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

    # --- 店铺参考数据（品牌 / 制造商 / 负责人） ------------------------------
    # 路径全部照抄老版 src/miaoshou_client.py，一个字符都不能猜：
    #   brand_list              → 老版 :289-290
    #   manufacturer_list       → 老版 :283-284
    #   responsible_person_list → 老版 :286-287
    # 这三个都是「店铺维度」的只读字典，用来填发布表单里的下拉框。
    def brand_list(self, shop_id: str | int) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_brand_list", {"shopId": int(shop_id)})

    def manufacturer_list(self, shop_id: str | int, refresh: int = 0) -> dict[str, Any]:
        # refresh 是上游自己的缓存开关（0/1），不是本地缓存；老版 CLI 的
        # --refresh 就是把它透传下去，这里保持同样的语义。
        return self.post(COLLECT_BOX_BASE + "get_manufacturer_list",
                         {"shopId": int(shop_id), "refresh": int(refresh)})

    def responsible_person_list(self, shop_id: str | int,
                               refresh: int = 0) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_responsible_person_list",
                         {"shopId": int(shop_id), "refresh": int(refresh)})

    # --- 类目发布要求 -------------------------------------------------------
    # 老版 :277-278。注意 cid 在 body 里是 int（老版显式 int(cid)），
    # 传字符串上游会返回参数不合法。
    def category_metadata(self, site: str, cid: str | int,
                          shop_ids: list[int]) -> dict[str, Any]:
        return self.post(COLLECT_BOX_BASE + "get_category_metadata",
                         {"site": site.upper(), "cid": int(cid),
                          "shopIds": [int(s) for s in shop_ids]})

    # --- AI 类目匹配 --------------------------------------------------------
    # 老版 :23 的 MATCH_CATEGORY_PATH + :233-239 的 match_category。
    # 上游是 `ai_match_cid_by_shop_ids`：给「采集箱明细 + 目标店铺」，让妙手自己
    # 猜一个 cid 出来。它**只给建议，不落库**（老版注释原话），所以可以放心
    # 在「商品没类目」时调它试探。
    #
    # 为什么限制 1–3 个店铺：上游接口按店铺逐个匹配，超过 3 个会直接报参数
    # 不合法（老版在客户端就拦了，不要在路由层才炸）。
    def match_category(self, detail_id: str | int,
                       shop_ids: list[int]) -> dict[str, Any]:
        """返回 AI 类目建议；不保存任何东西。"""
        wanted = [int(s) for s in shop_ids]
        if not wanted or len(wanted) > 3:
            raise MiaoshouError("类目匹配需要 1 到 3 个店铺", kind="error")
        return self.post(MATCH_CATEGORY_PATH, {
            "collectBoxDetailId": int(detail_id),
            "shopIds": wanted,
        })

    # --- 公共采集箱（载体重建） ---------------------------------------------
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
        """创建公共采集箱产品（把一件商品投放到公共采集箱）。

        POST /open/v1/product/common_collect_box/common_collect_box/add_common_collect_box_detail
        这是「往公共箱写入」的唯一入口——之前试的 save/add/push 都不存在。
        """
        return self.post(COMMON_BOX_BASE + "add_common_collect_box_detail",
                         dict(payload))

    def edit_common_box_detail(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """编辑公共采集箱产品。"""
        return self.post(COMMON_BOX_BASE + "edit_common_collect_box_detail",
                         dict(payload))

    def batch_delete_common_box_detail(self, detail_ids: list[int]) -> dict[str, Any]:
        """批量删除公共采集箱产品。"""
        return self.post(COMMON_BOX_BASE + "batch_delete_common_collect_box_detail",
                         {"commonCollectBoxDetailIds": [int(x) for x in detail_ids]})

    def fetch_item_to_common_box(self, collect_links: list[str]) -> dict[str, Any]:
        """通过货源链接采集货源（把 1688 链接直接采进公共采集箱）。

        POST .../fetch_item  Body: {collectLinks: [...]}，一次最多 50 条。
        """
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

    # --- 发布 ---------------------------------------------------------------
    def publish_items(self, detail_ids: list[int], shop_ids: list[int]) -> dict[str, Any]:
        """发布产品：把采集箱草稿移入店铺。发布不可撤销，调用方必须先过三重保险。"""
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

    # --- 定价模板 -----------------------------------------------------------
    def price_templates(self, *, site: str = "MY", name: str = "", page_no: int = 1,
                        page_size: int = 20) -> dict[str, Any]:
        if page_no < 1 or not 1 <= page_size <= 20:
            raise MiaoshouError("定价模板分页参数无效", kind="error")
        body: dict[str, Any] = {"site": site.upper(), "pageNo": page_no, "pageSize": page_size}
        if name:
            body["name"] = name
        return self.post(PRICE_TEMPLATE_BASE + "get_price_template_list", body)

    def price_site_defaults(self) -> dict[str, Any]:
        """站点默认定价（老版 :274-275）。

        body 是空对象，**不带 site**：老版就是这么调的，上游按「当前 appKey
        所属站点」返回，塞一个 site 进去反而可能被当成非法参数。所以路由层的
        site 只用于回显与校验，不下传。
        """
        return self.post(PRICE_TEMPLATE_BASE + "get_site_default_setting", {})

    # --- 品牌分页 -----------------------------------------------------------
    # 上游 `get_brand_list` 是**游标分页**：实测 MY 店铺一次回 101 行
    # （100 个品牌 + 1 行 brandId=0 的「无品牌」合计行），同时给出
    # `data.totalCount=10000` 和 `data.nextPageToken="cGFnZV9udW1iZXI9Mg=="`。
    # 老版 client（tk-product-automation/src/miaoshou_client.py:289-290）和它的
    # 唯一调用方（cli.py:213 `cmd_brands` → `_reference_list`）都只打印一页，
    # 从不看 nextPageToken，所以「第 101 个之后的品牌搜不到」在老版就存在。
    #
    # 翻页只能用 nextPageToken，不能用 pageNo：token 解出来是
    # `page_number=2` 这种被服务端编码过的游标，页码语义不在协议里。
    def brand_list_page(self, shop_id: str | int, *, page_token: str = "",
                        page_size: int = 100, name: str = "") -> dict[str, Any]:
        """拉一页品牌。返回 {items, nextPageToken, totalCount}。

        上游一页最多 100 行且必须靠 nextPageToken 翻页，页码翻页无效。
        """
        body: dict[str, Any] = {"shopId": int(shop_id)}
        # token 是服务端编码的不透明串，不做任何 trim / decode 以外的加工；
        # 空串表示「第一页」，此时绝对不能把 pageToken 塞进 body —— 上游会把
        # 空游标当成非法参数，而不是「从头开始」。
        if page_token:
            body["pageToken"] = page_token
        # 只有调用方显式改了页大小才传 pageSize：默认 100 时保持与老版 body
        # 逐字节一致（老版只发 shopId），避免多一个上游没文档的字段把请求打挂。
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
        """翻完所有页。max_pages 是保险丝，防止上游 nextPageToken 不收敛时死循环。

        返回 {items, pages, truncated, totalCount}。
        truncated=True 表示撞到 max_pages 上限还没翻完。
        """
        if max_pages < 1:
            raise MiaoshouError("max_pages 必须是不小于 1 的整数", kind="error")
        items: list[dict[str, Any]] = []
        seen: set[str] = set()          # 品牌 id 去重：上游相邻页会重叠
        token = ""
        pages = 0
        total: int | None = None
        truncated = False
        error = ""
        while True:
            # 先判断保险丝再发请求：撞上限时不该多打一次上游
            if pages >= max_pages:
                truncated = True
                break
            try:
                page = self.brand_list_page(shop_id, page_token=token, name=name)
            except Exception as exc:  # noqa: BLE001
                # 第一页就失败 = 一条数据都没有，没有「保住已拿到的页」可言，
                # 直接上抛：路由层要把它翻成 502 / supported:false 的错误信封，
                # 而不是 200 + 空列表（那会让前端以为这个店真没有品牌）。
                if pages == 0:
                    raise
                # 翻到一半失败不能整体抛：前几页是真实数据，丢掉等于「本来能搜到
                # 的品牌又搜不到了」。把已拿到的页交出去，同时如实标 truncated。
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
    """判断是否妙手的限流响应。

    2026-11-20 实测补上「请求太频繁」：压测时抓到的原文是

        妙手接口失败 [fail]：请求太频繁，请稍后重试

    原来的关键词表里有 `频率` / `限流` / `qps`，但**没有**这句 ——
    于是它被归成「业务错误」，既不退避也不抬高 Pacer 间隔，
    结果是「被限流了却当成数据问题」，重试也不会好。
    """
    text = f"{code} {message}".lower()
    # 注意 "rate limit"（空格）与 "rate_limit"（下划线）是两种写法，
    # 只匹配下划线会漏掉「Rate limit reached」这类英文返回。
    return ("ratelimit" in text or "rate_limit" in text
            or "rate limit" in text or "qps" in text
            or "频率" in message or "限流" in message or "too many" in text
            # 「请求太频繁」「请求过于频繁」「操作太频繁」
            or "太频繁" in message or "过于频繁" in message
            # 英文变体
            or "frequent" in text or "throttl" in text)


def _is_transient_gateway(message: str) -> bool:
    """妙手网关的瞬时失败：HTTP 200 但 result=fail，重试一次就好。

    实测（2026-11-05，70 件认领）：「下游服务响应超时」「下游服务繁忙」
    会随机命中单次调用，隔一两秒重试必成功。它不是限流（不该走退避 5 轮），
    也不是业务错误（不该判成数据问题让用户去改商品）。
    """
    text = str(message or "")
    return any(marker in text for marker in (
        "下游服务响应超时", "下游服务繁忙", "下游服务超时",
        "系统繁忙", "服务暂不可用", "gateway timeout"));  # noqa: E703
