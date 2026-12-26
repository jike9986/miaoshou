from __future__ import annotations
from typing import Any
from fastapi import APIRouter
from pydantic import Field
from api.deps import CredentialsHeader, DbSession, OperatorDep, require_permission, require_writable
from core import errors
from schemas.common import CamelModel
from services import account_service, audit_service, operator_service, price_template, sync_service
from services.account_service import map_upstream_error
from services.miaoshou import MiaoshouError
router = APIRouter(prefix="/sync", tags=["同步"])
class PriceTemplateRequest(CamelModel):
    site: str | None = Field(default=None, description="站点代码，默认 MY，自动转大写")
    name: str | None = Field(default=None, description="模板名关键字，空表示不过滤")
    pageNo: int | str | None = Field(default=None, description="页码，从 1 起")
    pageSize: int | str | None = Field(default=None, description="每页数量，1–20（上游限制）")
    accountId: str | None = Field(default=None, description="用哪个已保存账号的凭据")
    templateName: str | None = Field(
        default=None,
        description="同步时选哪一套上游模板；妙手有多套且不指定会报错并列名字")
    save: bool = Field(
        default=False,
        description="true 时把合并结果落库并设为当前模板；默认 false 只预览不落库")
class SourceLinkRequest(CamelModel):
    warehouseIds: list[str | int] | None = Field(
        default=None, description="要扫描的仓库 id（或 {detailId}:{shopId} 键）")
    all: bool = Field(default=False, description="扫描全部未删除商品，与 warehouseIds 互斥")
    limit: int | str | None = Field(default=None, description="最多扫描多少件，默认 500，上限 2000")
@router.post("/price-templates", summary="从妙手拉取定价模板列表（只读，不落库）")
def sync_price_templates(
    payload: PriceTemplateRequest,
    db: DbSession,
    operator: OperatorDep,
    credentials: CredentialsHeader = None,
) -> dict[str, Any]:
    if payload.save:
        operator_service.require_role(operator, "process")
        require_writable(db)
    account = account_service.resolve_account(db, payload.accountId, credentials)
    if payload.save:
        try:
            return sync_service.sync_price_templates(
                db, site=payload.site, account_id=account.id,
                template_name=payload.templateName or "", save=True,
                operator_id=getattr(operator, "id", None),
            )
        except price_template.PriceTemplateError as exc:
            raise errors.unprocessable(str(exc)) from None
        except MiaoshouError as exc:
            raise map_upstream_error(exc) from None
    client = account_service.account_client(account)
    try:
        return sync_service.fetch_price_templates(
            client,
            site=payload.site,
            name=payload.name,
            page_no=payload.pageNo,
            page_size=payload.pageSize,
        )
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    finally:
        client.close()
@router.get("/price-templates/preview", summary="定价模板同步预览（只读）")
def preview_price_templates(
    db: DbSession,
    site: str | None = None,
    accountId: str | None = None,
    templateName: str | None = None,
    credentials: CredentialsHeader = None,
) -> dict[str, Any]:
    account = account_service.resolve_account(db, accountId, credentials)
    try:
        return sync_service.sync_price_templates(
            db, site=site, account_id=account.id,
            template_name=templateName or "", save=False,
        )
    except price_template.PriceTemplateError as exc:
        return {"synced": False, "message": str(exc), "templates": [],
                "merged": None, "selected": "", "saved": False}
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
@router.post("/source-links", summary="从已有成品回收 1688 货源链接进池子",
             dependencies=[require_permission("carrier")])
def sync_source_links(payload: SourceLinkRequest, db: DbSession,
                      operator: OperatorDep) -> dict[str, Any]:
    scope = sync_service.plan_source_scan(
        warehouse_ids=payload.warehouseIds,
        scan_all=bool(payload.all),
        limit=payload.limit,
    )
    require_writable(db)
    with audit_service.guard(db, operator=operator, action="system.update",
                             target_kind="setting", target_id="carrier"):
        result = sync_service.harvest_source_links(db, scope)
    db.commit()
    audit_service.record(db, operator=operator, action="system.update",
                         target_kind="setting", target_id="carrier",
                         detail={"verb": "carrier.sync",
                                 "scanned": result.get("scanned") or 0,
                                 "added": result.get("added") or 0})
    db.commit()
    return result
