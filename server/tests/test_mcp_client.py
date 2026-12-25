"""妙手 MCP 客户端（services/mcp_service.py）测试。

协议事实（2026-12-23 实测）：
  · 只能 POST；GET 回 405
  · 密钥无效：HTTP 401 + JSON-RPC error data.code=invalidMcpKey
  · 响应可能是 application/json，也可能是 text/event-stream（SSE）
"""
from __future__ import annotations

import json

import pytest

from core import errors
from db.session import SessionLocal, init_db
from services import mcp_service


class _FakeResponse:
    def __init__(self, status_code: int, body: str, content_type: str = "application/json",
                 headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.text = body
        self.headers = {"content-type": content_type, **(headers or {})}


class _FakeClient:
    def __init__(self, response: _FakeResponse) -> None:
        self.response = response
        self.calls: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def post(self, url, content=None, headers=None, timeout=None):  # noqa: ANN001
        self.calls.append({"url": url, "content": content, "headers": headers})
        return self.response


def test_parse_sse_picks_matching_id() -> None:
    text = (
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":2,"result":{"tools":[]}}\n'
        "\n"
    )
    message = mcp_service._parse_sse(text, 2)
    assert message is not None
    assert message["result"] == {"tools": []}
    assert mcp_service._parse_sse(text, 9) is None


def test_invalid_key_maps_to_mcp_key_invalid(monkeypatch) -> None:
    body = json.dumps({"jsonrpc": "2.0", "id": None, "error": {
        "code": -32001, "message": "MCP密钥无效", "data": {"code": "invalidMcpKey"}}})
    fake = _FakeClient(_FakeResponse(401, body))
    monkeypatch.setattr(mcp_service, "_client", lambda: fake)
    with pytest.raises(errors.AppError) as exc:
        mcp_service._post("mcp_bad", {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert exc.value.code == "MCP_KEY_INVALID"


def test_sse_response_is_parsed(monkeypatch) -> None:
    body = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18"}}\n\n'
    fake = _FakeClient(_FakeResponse(200, body, content_type="text/event-stream"))
    monkeypatch.setattr(mcp_service, "_client", lambda: fake)
    message, _session = mcp_service._post("mcp_ok", {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert message["result"]["protocolVersion"] == "2025-06-18"


def test_key_storage_roundtrip() -> None:
    init_db()
    db = SessionLocal()
    try:
        saved = mcp_service.save_key(db, 987654, "mcp_abcdefgh1234")
        db.commit()
        assert saved["hint"] == "1234"
        assert mcp_service.get_key(db, 987654) == "mcp_abcdefgh1234"
        assert mcp_service.key_hint(db, 987654) == "1234"
        mcp_service.delete_key(db, 987654)
        db.commit()
        assert mcp_service.get_key(db, 987654) == ""
    finally:
        db.close()
