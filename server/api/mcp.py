from __future__ import annotations
from typing import Any
from fastapi import APIRouter, Query
from pydantic import Field
from api.deps import DbSession, OperatorDep, require_permission, require_writable
from core import errors
from schemas.common import CamelModel
from services import account_service, mcp_service
router = APIRouter(prefix="/mcp", tags=["妙手 MCP"])
class McpKeyRequest(CamelModel):
    accountId: str = Field(description="用哪个已保存的妙手账号")
    key: str = Field(description="妙手 MCP 管理页里的密钥（X-Mcp-Key）")
class McpCallRequest(CamelModel):
    accountId: str = Field(description="用哪个已保存的妙手账号")
    name: str = Field(description="MCP 工具名，如 ewmStatGoodsSaleDataSearchGoodsSaleDataPage")
    arguments: dict[str, Any] = Field(default_factory=dict, description="工具参数")
def _account(db: DbSession, operator: OperatorDep, account_id: Any):
    account = account_service.require_account(db, account_id)
    if not account_service.has_account_access(db, account.id, operator.id):
        raise errors.AppError(errors.FORBIDDEN, "无权访问该妙手账号的 MCP 配置", status=403)
    return account
@router.get("/status", summary="MCP 配置状态（是否已配密钥 / 末4位）")
def mcp_status(db: DbSession, operator: OperatorDep,
               accountId: str | None = Query(default=None)) -> dict[str, Any]:
    account = _account(db, operator, accountId)
    key = mcp_service.get_key(db, account.id)
    return {
        "accountId": str(account.id),
        "configured": bool(key),
        "hint": mcp_service.key_hint(db, account.id),
        "url": mcp_service._mcp_url(),
    }
@router.post("/key", summary="保存 MCP 密钥（先校验连通性再落库）",
             dependencies=[require_permission("automation")])
def save_mcp_key(payload: McpKeyRequest, db: DbSession,
                 operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    account = _account(db, operator, payload.accountId)
    checked = mcp_service.check_key(payload.key)
    saved = mcp_service.save_key(db, account.id, payload.key)
    db.commit()
    return {**saved, "toolCount": checked.get("toolCount", 0),
            "serverInfo": checked.get("serverInfo", {})}
@router.delete("/key", summary="删除 MCP 密钥",
               dependencies=[require_permission("automation")])
def delete_mcp_key(db: DbSession, operator: OperatorDep,
                   accountId: str | None = Query(default=None)) -> dict[str, Any]:
    require_writable(db)
    account = _account(db, operator, accountId)
    result = mcp_service.delete_key(db, account.id)
    db.commit()
    return result
@router.get("/tools", summary="列出 MCP 工具（210 个，带缓存）")
def mcp_tools(db: DbSession, operator: OperatorDep,
              accountId: str | None = Query(default=None),
              refresh: bool = Query(default=False)) -> dict[str, Any]:
    account = _account(db, operator, accountId)
    key = mcp_service.get_key(db, account.id)
    if not key:
        raise errors.AppError("MCP_KEY_INVALID", "还没有配置妙手 MCP 密钥", status=400)
    tools = mcp_service.list_tools(key, refresh=refresh)
    return {"accountId": str(account.id), "total": len(tools), "tools": tools}
@router.post("/call", summary="调用一个 MCP 工具",
             dependencies=[require_permission("automation")])
def mcp_call(payload: McpCallRequest, db: DbSession,
             operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    account = _account(db, operator, payload.accountId)
    key = mcp_service.get_key(db, account.id)
    if not key:
        raise errors.AppError("MCP_KEY_INVALID", "还没有配置妙手 MCP 密钥", status=400)
    result = mcp_service.call_tool(key, payload.name, payload.arguments)
    return {"accountId": str(account.id), "name": payload.name, "result": result}
@router.get("/accounts", summary="已配置 MCP 密钥的妙手账号列表")
def mcp_accounts(db: DbSession, operator: OperatorDep) -> dict[str, Any]:
    from models.account import Account
    keys = mcp_service._keys_map(db)
    rows: list[dict[str, Any]] = []
    for account in db.query(Account).filter(Account.status == "active").order_by(Account.id).all():
        if str(account.id) not in keys:
            continue
        if not account_service.has_account_access(db, account.id, operator.id):
            continue
        rows.append({
            "accountId": str(account.id),
            "name": account.name or f"账号 {account.id}",
            "hint": mcp_service.key_hint(db, account.id),
        })
    return {"accounts": rows}
