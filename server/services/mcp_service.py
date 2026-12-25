"""妙手 ERP MCP 客户端（Streamable HTTP）。

妙手 2026-12 开放的 MCP 服务：`POST https://j.erp.91miaoshou.com/mcp`

## 和现有 OpenAPI 通道的区别（别混用）

| | OpenAPI（`openapi-erp.91miaoshou.com`） | MCP（`j.erp.91miaoshou.com/mcp`） |
|---|---|---|
| 认证 | `x-app-key` + `x-timestamp` + `x-sign`（app_secret 签名） | `X-Mcp-Key`（与当前登录的妙手子账号绑定） |
| 形态 | 一堆 REST 路径 | 一个端点 + JSON-RPC 2.0（initialize → tools/list → tools/call） |
| 用途 | 我们已经在用的采集/草稿/发布链路 | 210 个工具：数据统计、利润、库存、订单、AI 文案/图片… |

两者是**独立通道**：MCP 密钥不是 app_key/app_secret，也不能拿它去签 OpenAPI 请求。
所以本模块只做 MCP，不碰 `services/miaoshou.py`。

## 协议事实（2026-12-23 实测）

  · 只能 POST：GET 回 405 `methodNotAllowed`
  · 密钥无效：HTTP 401 + `{"jsonrpc":"2.0","id":null,"error":{"code":-32001,
    "message":"MCP密钥无效","data":{"code":"invalidMcpKey"}}}`
  · 响应可能是 `application/json`，也可能是 `text/event-stream`（SSE）——
    两种都要能解析，否则换个响应模式就整条链路失效
  · 会话：initialize 的响应头可能带 `Mcp-Session-Id`，后续请求要回传
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

from core import errors
from core.config import get_settings

logger = logging.getLogger("aohuang.mcp")

PROTOCOL_VERSION = "2025-06-18"
CLIENT_NAME = "aohuang-listing"
CLIENT_VERSION = "0.1"
# tools/list 缓存：210 个工具一次响应几十 KB，界面上每次打开都重拉没必要。
TOOLS_CACHE_TTL_SECONDS = 300.0
# 单次调用超时。数据统计类工具（利润明细）可能跑十几秒。
CALL_TIMEOUT_SECONDS = 60.0
CONNECT_TIMEOUT_SECONDS = 15.0

_tools_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


class McpError(errors.AppError):
    """MCP 调用失败（上游错误 / 协议错误）。"""


def _mcp_url() -> str:
    return str(getattr(get_settings(), "mcp_url", "") or "").strip()


def _client() -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(CALL_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
        trust_env=True,
    )


def _headers(key: str, session_id: str | None) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Mcp-Key": key,
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    return headers


def _parse_sse(text: str, want_id: Any) -> dict[str, Any] | None:
    """从 SSE 响应里挑出 id 匹配的那条 JSON-RPC 消息。"""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            message = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == want_id:
            return message
    return None


def _post(key: str, body: dict[str, Any], *, session_id: str | None = None,
          timeout: float | None = None) -> tuple[dict[str, Any], str | None]:
    """发一条 JSON-RPC 请求，返回 (响应消息, 会话 id)。"""
    url = _mcp_url()
    if not url:
        raise McpError("UPSTREAM_ERROR", "未配置妙手 MCP 地址", status=500)
    if not str(key or "").strip():
        raise McpError("MCP_KEY_INVALID", "还没有配置妙手 MCP 密钥", status=400)
    try:
        with _client() as client:
            response = client.post(
                url, content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=_headers(key, session_id),
                timeout=httpx.Timeout(timeout or CALL_TIMEOUT_SECONDS,
                                      connect=CONNECT_TIMEOUT_SECONDS),
            )
    except httpx.TimeoutException:
        raise McpError("UPSTREAM_TIMEOUT", "妙手 MCP 响应超时，请稍后重试", status=504) from None
    except httpx.HTTPError as exc:
        raise McpError("UPSTREAM_ERROR", f"连不上妙手 MCP：{type(exc).__name__}",
                       status=502) from None

    content_type = str(response.headers.get("content-type") or "").lower()
    text = response.text
    message: dict[str, Any] | None = None
    if "text/event-stream" in content_type:
        message = _parse_sse(text, body.get("id"))
    if message is None:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            message = parsed
        elif isinstance(parsed, list):
            message = next((item for item in parsed
                            if isinstance(item, dict) and item.get("id") == body.get("id")),
                           None)
    if message is None:
        # 通知类请求（没有 id）可能回 202 空体
        if response.status_code in (200, 202, 204) and "id" not in body:
            return {}, response.headers.get("mcp-session-id")
        raise McpError("UPSTREAM_ERROR",
                       f"妙手 MCP 返回了无法解析的响应（HTTP {response.status_code}）",
                       status=502)

    error = message.get("error")
    if isinstance(error, dict):
        code = str((error.get("data") or {}).get("code") or "")
        text_msg = str(error.get("message") or "妙手 MCP 调用失败")
        if response.status_code == 401 or code == "invalidMcpKey":
            raise McpError("MCP_KEY_INVALID", "妙手 MCP 密钥无效或已重置，请重新填写",
                           status=400, details={"upstreamCode": code or "invalidMcpKey"})
        raise McpError("UPSTREAM_ERROR", text_msg, status=502,
                       details={"upstreamCode": code, "upstreamCodeNumber": error.get("code")})
    return message, response.headers.get("mcp-session-id")


def _handshake(key: str) -> tuple[str | None, dict[str, Any]]:
    """initialize + notifications/initialized，返回 (会话 id, 服务器信息)。"""
    message, session_id = _post(key, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
        },
    })
    result = message.get("result") or {}
    try:
        _post(key, {"jsonrpc": "2.0", "method": "notifications/initialized"},
              session_id=session_id, timeout=CONNECT_TIMEOUT_SECONDS)
    except McpError:
        # 通知失败不影响后续调用（有些实现直接忽略）
        logger.debug("MCP notifications/initialized 失败（忽略）", exc_info=True)
    return session_id, result


def check_key(key: str) -> dict[str, Any]:
    """连通性 + 密钥校验。返回服务器信息与工具数量。"""
    session_id, result = _handshake(key)
    tools = _fetch_tools(key, session_id)
    info = result.get("serverInfo") if isinstance(result, dict) else None
    return {
        "ok": True,
        "serverInfo": info if isinstance(info, dict) else {},
        "protocolVersion": str((result or {}).get("protocolVersion") or ""),
        "toolCount": len(tools),
    }


def _fetch_tools(key: str, session_id: str | None) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(20):  # 防死循环：210 个工具最多几页
        params: dict[str, Any] = {}
        if cursor:
            params["cursor"] = cursor
        message, _sid = _post(key, {"jsonrpc": "2.0", "id": 2,
                                    "method": "tools/list", "params": params},
                              session_id=session_id)
        result = message.get("result") or {}
        page = result.get("tools") or []
        tools.extend(item for item in page if isinstance(item, dict))
        cursor = result.get("nextCursor") or None
        if not cursor:
            break
    return tools


def list_tools(key: str, *, refresh: bool = False) -> list[dict[str, Any]]:
    """列出 MCP 工具（带缓存）。"""
    cache_key = str(key or "")[-12:]
    now = time.time()
    cached = _tools_cache.get(cache_key)
    if not refresh and cached and now - cached[0] < TOOLS_CACHE_TTL_SECONDS:
        return cached[1]
    session_id, _result = _handshake(key)
    tools = _fetch_tools(key, session_id)
    _tools_cache[cache_key] = (now, tools)
    return tools


def call_tool(key: str, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """调用一个 MCP 工具，返回原始 result（content / isError）。"""
    tool_name = str(name or "").strip()
    if not tool_name:
        raise errors.validation("缺少工具名", field="name")
    session_id, _result = _handshake(key)
    message, _sid = _post(key, {
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments or {}},
    }, session_id=session_id)
    return message.get("result") or {}


def call_tool_json(key: str, name: str, arguments: dict[str, Any] | None = None) -> Any:
    """调工具并把 `content[].text` 里的 JSON 解析出来。

    MCP 的 tools/call 结果长这样：
        {"content":[{"type":"text","text":"{\\"data\\":{...}}"}],"isError":false}
    业务数据是**字符串里再套一层 JSON**，不解析的话前端只能看到一坨转义文本。
    """
    result = call_tool(key, name, arguments)
    if result.get("isError"):
        text = ""
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text += str(item.get("text") or "")
        raise McpError("UPSTREAM_ERROR", text.strip() or "妙手 MCP 工具返回错误", status=502)
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            raw = str(item.get("text") or "").strip()
            if not raw:
                continue
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw
    return result


def call_business_tool_json(key: str, tool_name: str,
                            params: dict[str, Any] | None = None) -> Any:
    """调一个**业务工具**（240 个里的任意一个）。

    MCP 端 `tools/list` 只暴露 5 个元工具（`callTool` / `getToolGroupList` /
    `getToolListByGroup` / `productShopGetShopList` / `echo`），业务工具必须走
    `callTool`：直接拿业务工具名去 tools/call 会得到
    `Unknown tool: invalid_tool_name`（2026-12-23 实测）。
    """
    return call_tool_json(key, "callTool", {"toolName": tool_name, "params": params or {}})


def clear_cache() -> None:
    _tools_cache.clear()


# --- 密钥存储 ---------------------------------------------------------------
#
# 存在 settings 表的 `mcp_keys` 里：{accountId: {"enc": 密文, "hint": 末4位}}。
# 用 settings 而不是给 accounts 加列：加列要动模型 + Alembic 迁移 + 部署清单
# 三处，而这里只是「一个账号配一把钥匙」，settings 的 JSON 值正好装得下。
# 密文走 services.crypto（与 app_secret 同一套），明文永不下行。
MCP_KEYS_SETTING = "mcp_keys"


def _keys_map(db: Any) -> dict[str, Any]:
    from services import setting_service

    raw = setting_service.get(db, MCP_KEYS_SETTING, {})
    return dict(raw) if isinstance(raw, dict) else {}


def save_key(db: Any, account_id: Any, key: str) -> dict[str, Any]:
    """保存某账号的 MCP 密钥（加密），返回 {hint, configured}。"""
    from services import crypto, setting_service

    text = str(key or "").strip()
    if not text:
        raise errors.validation("MCP 密钥不能为空", field="key")
    if len(text) > 512:
        raise errors.validation("MCP 密钥过长", field="key")
    aid = str(account_id or "").strip()
    if not aid:
        raise errors.validation("缺少 accountId", field="accountId")
    data = _keys_map(db)
    data[aid] = {"enc": crypto.encrypt(text), "hint": text[-4:]}
    setting_service.put(db, MCP_KEYS_SETTING, data)
    clear_cache()
    return {"accountId": aid, "hint": text[-4:], "configured": True}


def get_key(db: Any, account_id: Any) -> str:
    """取某账号的 MCP 密钥明文；没配返回空串。"""
    from services import crypto

    entry = _keys_map(db).get(str(account_id or "").strip())
    if not isinstance(entry, dict):
        return ""
    enc = str(entry.get("enc") or "")
    if not enc:
        return ""
    try:
        return crypto.decrypt(enc)
    except Exception:  # noqa: BLE001 - 解不开按「没配」处理，界面提示重新填写
        logger.warning("MCP 密钥解密失败 accountId=%s", account_id)
        return ""


def key_hint(db: Any, account_id: Any) -> str:
    entry = _keys_map(db).get(str(account_id or "").strip())
    return str(entry.get("hint") or "") if isinstance(entry, dict) else ""


def delete_key(db: Any, account_id: Any) -> dict[str, Any]:
    from services import setting_service

    aid = str(account_id or "").strip()
    data = _keys_map(db)
    data.pop(aid, None)
    setting_service.put(db, MCP_KEYS_SETTING, data)
    clear_cache()
    return {"accountId": aid, "configured": False}
