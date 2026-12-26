from __future__ import annotations
from typing import Any
from fastapi import APIRouter
from pydantic import Field
from api.deps import DbSession, OperatorDep, require_permission, require_writable
from core import errors
from schemas.common import CamelModel
from services import audit_service, title_service
router = APIRouter(prefix="/titles", tags=["标题清理"])
class TitlePreviewRequest(CamelModel):
    titles: list[str] = Field(default_factory=list)
    warehouse_ids: list[str] = Field(default_factory=list)
    limit: int | None = None
    refresh_years: bool = False
class TitlePatchRequest(CamelModel):
    title: str | None = None
    clean: bool = False
class TitleSaveRequest(CamelModel):
    accountId: str | None = None
    detailId: str | None = None
    shopId: str | None = None
    title: str = ""
    confirm: bool = False
    reviewConfirmed: bool = False
    revision: str = ""
@router.post("/preview", summary="标题清理预览（不写库、不调妙手）")
def preview_titles(payload: TitlePreviewRequest, db: DbSession,
                   operator: OperatorDep) -> dict[str, Any]:
    return title_service.preview(db, titles=payload.titles,
                                 warehouse_ids=payload.warehouse_ids,
                                 limit=payload.limit,
                                 refresh_years=payload.refresh_years,
                                 operator_id=operator.id)
@router.post("/save-to-miaoshou", summary="把标题写回妙手草稿并回读确认",
             dependencies=[require_permission("process")])
def save_to_miaoshou(payload: TitleSaveRequest, db: DbSession,
                     operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    from core.utils import product_key
    from services import title_save_service
    if not payload.detailId or not payload.shopId:
        raise errors.validation("需要 detailId 与 shopId", field="detailId")
    target = product_key(payload.detailId, payload.shopId)
    with audit_service.guard(db, operator=operator, action="title.save",
                             target_kind="product", target_id=target,
                             shop_id=str(payload.shopId),
                             detail={"detailId": str(payload.detailId)}):
        result = title_save_service.save_title(
            db,
            account_id=payload.accountId,
            detail_id=payload.detailId,
            shop_id=payload.shopId,
            title=payload.title,
            confirm=payload.confirm is True,
            review_confirmed=payload.reviewConfirmed is True,
            expected_revision=payload.revision,
        )
        db.commit()
    audit_service.record(db, operator=operator, action="title.save",
                         target_kind="product", target_id=target,
                         shop_id=str(payload.shopId),
                         detail={"detailId": str(payload.detailId),
                                 "title": str(payload.title or "")[:200]})
    db.commit()
    return result
@router.patch("/{ident}", summary="保存单个商品标题（只改本地，不回写妙手草稿）",
              dependencies=[require_permission("process")])
def save_title(ident: str, payload: TitlePatchRequest, db: DbSession,
               operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    if payload.title is None:
        raise errors.validation("请提供要保存的标题", field="title")
    with audit_service.guard(db, operator=operator, action="title.save",
                             target_kind="product", target_id=str(ident)):
        result = title_service.save(db, ident, title=payload.title,
                                    clean=payload.clean)
        db.commit()
    audit_service.record(db, operator=operator, action="title.save",
                         target_kind="product", target_id=str(ident),
                         detail={"title": str(payload.title or "")[:200],
                                 "clean": bool(payload.clean)})
    db.commit()
    return result
