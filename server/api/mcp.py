"""妙手 MCP 路由：配密钥、看工具清单、调工具。

MCP 是妙手 2026-12 开放的独立通道（`j.erp.91miaoshou.com/mcp`，`X-Mcp-Key`），
和我们在用的 OpenAPI（app_key/app_secret 签名）不是一回事 —— 见
`services/mcp_service.py` 顶部对照表。

为什么做成「通用工具台」而不是直接接进上品流程：
  · 上品链路（采集→草稿→发布）已经有 OpenAPI 版本，而且带幂等/回执/待核对
    一整套状态机，换成 MCP 等于重写一遍，风险不对等；
  · MCP 的 210 个工具里真正补我们短板的是**数据类**（销量/周转/利润/订单/库存）
    和 **AI 文案类**，这些以前软件里根本没有。
所以先开一个「配密钥 → 看工具 → 调工具」的入口，让运营能在软件里直接用这些能力。
"""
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
    # 先拿这把钥匙真去握一次手：存进去才发现无效，用户以为配好了、调工具才报错。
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
    """只列配了 MCP 密钥的账号 —— 采购页的账号下拉框用这个。

    没配密钥的账号调不了 MCP，列出来只会让人选到空页面。
    2026-12-23 目前只有刘苓苓（账号 35）配了。
    """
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
