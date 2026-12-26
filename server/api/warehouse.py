from __future__ import annotations
import json
import time
from collections.abc import Mapping
from typing import Any
from fastapi import APIRouter, Query, Request
from pydantic import Field
from sqlalchemy.orm import Session
from api.deps import CredentialsHeader, DbSession, OperatorDep, require_permission, require_writable
from api.helpers import parse_bool
from core import errors
from core.utils import money, now_ts, to_decimal
from models.product import Product
from schemas.common import CamelModel
from schemas.requests import (
    BatchCategoryRequest,
    BatchDeleteRequest,
    CustomCategoryRequest,
    ProductImagesPatch,
    ProductPatch,
    ProductQualityReviewRequest,
)
from services import (
    account_service,
    audit_service,
    operator_service,
    price_template,
    product_service,
    setting_service,
    warehouse_service,
)
from services.warehouse_service import bump_revision, revision_guard
PRICE_PREVIEW_MAX_ITEMS = 200
class PricePreviewItem(CamelModel):
    warehouseId: str | None = None
    key: str | None = None
    detailId: str | None = None
    shopId: str | None = None
class PricePreviewRequest(CamelModel):
    items: list[PricePreviewItem] = Field(default_factory=list)
    template: str | None = None
    exchangeRate: str | float | None = None
class PreSaveGateRequest(CamelModel):
    warehouseId: str | None = None
    detailId: str | None = None
    shopId: str | None = None
    allowTitleReview: bool = False
    allowImageReview: bool = False
    skipImages: bool = False
    retryOcr: bool = False
class ConfirmSaveRequest(CamelModel):
    detailId: str
    shopId: str
    payloadHash: str
    confirm: bool = False
    accountId: str | None = None
    language: str | None = None
    groupId: str | None = None
    template: str | None = None
    exchangeRate: str | float | None = None
    allowTitleReview: bool = False
    allowImageReview: bool = False
    skipImageReview: bool = False
LIVE_CHECK_MAX = 30
PAGE_SIZE_HARD_CAP = 1000
router = APIRouter(
    prefix="/warehouse",
    tags=["成品仓库"],
    dependencies=[require_permission("warehouse")],
)
@router.get("", summary="分页 + 类目 + 分组 + 搜索")
def list_warehouse(
    db: DbSession,
    operator: OperatorDep,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=1000),
    categoryId: str | None = None,
    cid: str | None = None,
    groupId: str | None = None,
    group: str | None = None,
    q: str | None = None,
    accountId: str | None = None,
    claimAccountId: str | None = None,
    status: str | None = None,
    claimed: str | None = None,
    qualityStatus: str | None = Query(default=None, pattern="^(verified|needs_review)$"),
    sourceStatus: str | None = Query(default=None, pattern="^(missing|present)$"),
    sort: str = "savedDesc",
) -> dict[str, Any]:
    claimed_flag = None if claimed in (None, "") else parse_bool(claimed, "claimed")
    pageSize = min(pageSize, PAGE_SIZE_HARD_CAP)
    return warehouse_service.list_products(
        db, page=page, page_size=pageSize, category_id=categoryId, cid=cid,
        group_id=groupId, group=group, q=q, account_id=accountId, status=status,
        quality_status=qualityStatus, source_status=sourceStatus,
        claimed=claimed_flag, sort=sort,
        operator_id=operator.id, claim_account_id=claimAccountId,
        operator=operator)
@router.post("/reconcile-claims", summary="按妙手采集箱核对当前学员认领状态")
def reconcile_claims(db: DbSession, operator: OperatorDep,
                     accountId: str = Query(...)) -> dict[str, int]:
    require_writable(db)
    result = warehouse_service.reconcile_member_claims(
        db, operator_id=operator.id, account_id=accountId)
    db.commit()
    return result
@router.get("/automation-results", summary="自动化处理成功记录",
            dependencies=[require_permission("process")])
def list_automation_results(
    db: DbSession,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=24, ge=1, le=100),
) -> dict[str, Any]:
    return warehouse_service.list_automation_results(db, page=page, page_size=pageSize)
class AutomationResultsImportRequest(CamelModel):
    ids: list[str] = Field(default_factory=list)
    groupId: str | int | None = None
@router.post("/automation-results/import", summary="将自动化结果加入成品仓库",
             dependencies=[require_permission("process")])
def import_automation_results(payload: AutomationResultsImportRequest,
                              db: DbSession, operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    with audit_service.guard(db, operator=operator,
                             action="warehouse.automation_results.import",
                             target_kind="product", target_id=""):
        result = warehouse_service.admit_automation_results(
            db, payload.ids, group_id=payload.groupId)
        db.commit()
    for ident in result["ids"]:
        audit_service.record(
            db, operator=operator, action="warehouse.automation_results.import",
            target_kind="product", target_id=ident,
            detail={"batchSize": result["added"]})
    db.commit()
    return result
@router.get("/stats", summary="仓库统计与筛选面板")
def warehouse_stats(db: DbSession, operator: OperatorDep,
                    accountId: str | None = None) -> dict[str, Any]:
    account_id: int | None = None
    if accountId:
        try:
            account_id = int(accountId)
        except (TypeError, ValueError):
            raise errors.validation("accountId 须为数字", field="accountId") from None
    return {"stats": warehouse_service.stats(
                db, account_id=account_id, operator_id=operator.id),
            "facets": warehouse_service.facets(db, operator_id=operator.id)}
@router.get("/custom-categories", summary="自定义分类标签列表")
def list_custom_categories(db: DbSession) -> dict[str, Any]:
    return {"categories": warehouse_service.custom_categories(db)}
@router.post("/custom-categories", status_code=201, summary="新建自定义分类标签",
             dependencies=[require_permission("process")])
def create_custom_category(payload: CustomCategoryRequest, db: DbSession,
                           operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    result = warehouse_service.add_custom_category(db, payload.name)
    db.commit()
    audit_service.record(db, operator=operator, action="warehouse.batch_category",
                         target_kind="category", target_id=str(payload.name or "")[:64],
                         detail={"name": str(payload.name or "")[:64],
                                 "verb": "create"})
    db.commit()
    return {"categories": result}
@router.patch("/custom-categories", summary="重命名自定义分类标签",
              dependencies=[require_permission("process")])
def patch_custom_category(payload: CustomCategoryRequest, db: DbSession,
                          operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    result = warehouse_service.rename_custom_category(db, payload.oldName, payload.name)
    db.commit()
    audit_service.record(db, operator=operator, action="warehouse.batch_category",
                         target_kind="category",
                         target_id=str(payload.oldName or "")[:64],
                         detail={"from": str(payload.oldName or "")[:64],
                                 "to": str(payload.name or "")[:64],
                                 "verb": "rename"})
    db.commit()
    return {"categories": result}
@router.delete("/custom-categories", summary="删除自定义分类标签",
               dependencies=[require_permission("process")])
async def delete_custom_category(request: Request, db: DbSession,
                                 name: str | None = None) -> dict[str, Any]:
    require_writable(db)
    target = name or request.query_params.get("name") or ""
    if not str(target).strip():
        raw = await request.body()
        if raw:
            try:
                body = json.loads(raw)
            except ValueError:
                raise errors.validation("请求体不是合法 JSON", field="name") from None
            if isinstance(body, dict):
                target = body.get("name") or ""
    if not str(target).strip():
        raise errors.validation("分类名不能为空", field="name")
    result = warehouse_service.remove_custom_category(db, target)
    db.commit()
    return {"categories": result}
@router.get("/source-item-ids", summary="仓库商品里出现过的 1688 offer id")
def source_item_ids(db: DbSession, operator: OperatorDep,
                    accountId: str | None = None) -> dict[str, Any]:
    if operator_service.role_of(operator) == operator_service.ROLE_MEMBER:
        if accountId:
            account_service.require_account(db, accountId)
        else:
            account = account_service.current_account(db)
            accountId = str(account.id) if account is not None else "0"
    ids = warehouse_service.all_source_item_ids(db, account_id=accountId)
    return {"ids": ids, "total": len(ids)}
@router.get("/source-links", summary="批量检查货源链接状态")
def source_links(db: DbSession, operator: OperatorDep,
                 status: str | None = None,
                 live: int = 0,
                 limit: int = 500,
                 productId: int | None = None) -> dict[str, Any]:
    from services import source_link as source_link_service
    if operator_service.role_of(operator) == operator_service.ROLE_MEMBER:
        raise errors.AppError(errors.FORBIDDEN_ORIGIN,
                              "学员无权查看货源链接", status=403)
    wanted = str(status or "").strip()
    capped = max(1, min(int(limit or 500), 2000))
    if live and productId is None and capped > LIVE_CHECK_MAX:
        raise errors.validation(
            f"实时核验一次最多 {LIVE_CHECK_MAX} 件（每件约 0.9 秒），"
            f"请缩小范围或改用本地检查（去掉 live 参数）",
            field="limit", value=capped)
    client = None
    if live:
        try:
            account = account_service.current_account(db)
            if account is not None:
                client = account_service.account_client(account)
        except Exception:  # noqa: BLE001 - 拿不到账号就降级成本地检查
            client = None
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    try:
        query = warehouse_service.active_query(db).filter(
            Product.status == "ready").order_by(Product.id.asc())
        if productId is not None:
            query = query.filter(Product.id == int(productId))
        for product in query.limit(capped).all():
            checked = source_link_service.check_payload_source(
                product.payload, client=client if live else None)
            decision = str(checked.get("status") or "")
            counts[decision] = counts.get(decision, 0) + 1
            if wanted and decision != wanted:
                continue
            rows.append({
                "productId": product.id,
                "detailId": product.detail_id,
                "title": product.title,
                "groupId": product.group_id,
                "status": decision,
                "url": checked.get("url") or "",
                "offerId": checked.get("offerId") or "",
                "offerTitle": checked.get("title") or "",
                "error": checked.get("error") or "",
            })
    finally:
        if client is not None:
            client.close()
    return {"rows": rows, "total": len(rows), "counts": counts, "live": bool(live)}
@router.post("/{ident}/source-link", summary="设置商品的 1688 货源链接",
             dependencies=[require_permission("process")])
def set_source_link(ident: str, payload: dict[str, Any], db: DbSession,
                    operator: OperatorDep) -> dict[str, Any]:
    from services import source_link as source_link_service
    if operator_service.role_of(operator) == operator_service.ROLE_MEMBER:
        raise errors.AppError(errors.FORBIDDEN_ORIGIN,
                              "学员无权修改货源链接", status=403)
    require_writable(db)
    raw = str((payload or {}).get("url") or "").strip()
    if not raw:
        raise errors.validation("货源链接不能为空", field="url")
    normalized = source_link_service.normalize_source_url(raw)
    if not normalized:
        raise errors.validation("认不出这是 1688 货源链接", field="url", value=raw)
    offer = source_link_service.extract_offer_id(normalized)
    product = warehouse_service.resolve_product(db, ident)
    revision_guard(db, product, None, action="修改货源链接")
    stored = dict(product.payload) if isinstance(product.payload, dict) else {}
    stored["sourceUrl"] = normalized
    if offer:
        stored["sourceItemId"] = offer
    stored["sourceCapturedAt"] = time.time()
    stored["sourceManual"] = True
    product.payload = stored
    product.updated_at = now_ts()
    bump_revision(product)
    if product.automation_result and product.draft_verified_revision is not None:
        product.draft_verified_revision = int(product.revision or 0)
    db.commit()
    return {"ok": True, "productId": product.id, "url": normalized,
            "offerId": offer}
@router.api_route("/price-preview", methods=["GET", "PUT", "PATCH", "DELETE"],
                  include_in_schema=False)
def price_preview_wrong_method() -> None:
    raise errors.AppError(errors.VALIDATION_ERROR,
                          "价格试算请用 POST /api/v1/warehouse/price-preview",
                          status=405)
@router.post("/price-preview", summary="按模板试算售价（不发布、不写库、不调上游）")
def price_preview(payload: PricePreviewRequest, db: DbSession,
                  operator: OperatorDep) -> dict[str, Any]:
    if not payload.items:
        raise errors.validation("请至少选择一件要试算的商品", field="items")
    if len(payload.items) > PRICE_PREVIEW_MAX_ITEMS:
        raise errors.validation(f"一次最多试算 {PRICE_PREVIEW_MAX_ITEMS} 件商品",
                                field="items", value=len(payload.items))
    template = _preview_template(db, payload.template,
                                 operator_id=getattr(operator, "id", None))
    rate = payload.exchangeRate
    if rate not in (None, ""):
        try:
            rate_value = float(str(rate))
        except (TypeError, ValueError):
            raise errors.validation("汇率必须是数字", field="exchangeRate",
                                    value=rate) from None
        if not 0 < rate_value <= 1000:
            raise errors.validation("汇率必须大于 0 且不超过 1000",
                                    field="exchangeRate", value=rate)
        rate = rate_value
    entries: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for index, item in enumerate(payload.items):
        entry, warning = _preview_one(
            db, index, item, template, rate, operator_id=operator.id)
        if entry is not None:
            entries.append(entry)
        if warning is not None:
            warnings.append(warning)
    return {
        "template": {
            "name": template.get("name"),
            "site": template.get("site"),
            "sellingCurrency": "MYR",
        },
        "exchangeRate": rate,
        "items": entries,
        "total": len(payload.items),
        "repriced": len(entries),
        "skipped": len(payload.items) - len(entries),
        "warnings": warnings,
    }
@router.get("/{ident}", summary="商品详情（id 或 warehouseKey）")
def warehouse_detail(
    ident: str,
    db: DbSession,
    operator: OperatorDep,
    credentials: CredentialsHeader = None,
    includePayload: str | None = None,
    claimAccountId: str | None = None,
) -> dict[str, Any]:
    include = parse_bool(includePayload, "includePayload", False)
    return warehouse_service.detail(db, ident, include_payload=include,
                                    operator_id=operator.id,
                                    claim_account_id=claimAccountId)
@router.post("/{ident}/claim", summary="认领成品商品",
             dependencies=[require_permission("product_claim")])
def claim_product(ident: str, db: DbSession, operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    claim = warehouse_service.claim_product(db, ident, operator.id)
    db.commit()
    return {
        "id": str(claim.id),
        "productId": str(claim.product_id),
        "ownerOperatorId": str(claim.owner_operator_id),
        "status": claim.status,
        "claimedAt": claim.claimed_at,
    }
@router.patch("/{ident}/quality-review", summary="核验商品重量与包裹尺寸",
              dependencies=[require_permission("process")])
def review_product_quality(ident: str, payload: ProductQualityReviewRequest,
                           db: DbSession, operator: OperatorDep) -> dict[str, Any]:
    if operator_service.role_of(operator) not in {
            operator_service.ROLE_ADMIN, operator_service.ROLE_TEACHER}:
        raise errors.AppError(
            "FORBIDDEN", "只有老师或管理员可以核验商品重量与尺寸", status=403,
            details={"role": operator_service.role_of(operator)})
    require_writable(db)
    with audit_service.guard(db, operator=operator,
                             action="warehouse.quality_review",
                             target_kind="product", target_id=ident):
        result = warehouse_service.review_product_quality(
            db, ident, weight_kg=payload.weightKg,
            package_length=payload.packageLength,
            package_width=payload.packageWidth,
            package_height=payload.packageHeight,
            source=payload.source, evidence=payload.evidence,
            operator_id=operator.id, operator_name=operator.name,
            expected_revision=payload.expectedRevision)
    audit_service.record(
        db, operator=operator, action="warehouse.quality_review",
        target_kind="product", target_id=ident,
        detail={"fields": ["weight", "packageLength", "packageWidth",
                            "packageHeight"],
                "site": result["qualityReview"]["site"],
                "source": result["qualityReview"]["source"]})
    db.commit()
    return result
@router.patch("/{ident}", summary="改类目 / 分组 / 标题",
              dependencies=[require_permission("process")])
def patch_product(ident: str, payload: ProductPatch, db: DbSession,
                  operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    body = payload.model_dump(exclude_unset=True, by_alias=False)
    expected_revision = body.pop("expectedRevision", None)
    if not body:
        raise errors.validation(
            "至少提供一个要修改的字段（categoryId / cid / groupId / title）")
    set_category = "categoryId" in body or "cid" in body
    set_group = "groupId" in body
    with audit_service.guard(db, operator=operator, action="warehouse.patch",
                             target_kind="product", target_id=ident):
        result = warehouse_service.update(
            db, ident,
            category_id=body.get("categoryId"),
            cid=body.get("cid"),
            name=body.get("name"),
            group_id=body.get("groupId"),
            title=body.get("title"),
            set_category=set_category,
            set_group=set_group,
            operator_id=getattr(operator, "id", None),
            expected_revision=expected_revision,
        )
    audit_service.record(db, operator=operator, action="warehouse.patch",
                         target_kind="product", target_id=ident,
                         detail={"fields": sorted(body)})
    db.commit()
    return result
@router.delete("/{ident}", summary="软删除商品",
               dependencies=[require_permission("process")])
def delete_product(ident: str, db: DbSession,
                   operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    with audit_service.guard(db, operator=operator, action="warehouse.delete",
                             target_kind="product", target_id=ident):
        result = warehouse_service.delete(db, ident)
    audit_service.record(db, operator=operator, action="warehouse.delete",
                         target_kind="product", target_id=ident)
    db.commit()
    return result
class TranslateColorsRequest(CamelModel):
    language: str = "ms"
@router.post("/{ident}/translate-colors", summary="补翻颜色（只改本地仓库，不重跑完整处理）",
             dependencies=[require_permission("process")])
def translate_colors(ident: str, body: TranslateColorsRequest,
                     db: DbSession, operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    from copy import deepcopy
    product = warehouse_service.resolve_product(db, ident)
    payload = deepcopy(product.payload) if isinstance(product.payload, dict) else {}
    language = str(body.language or "ms").strip() or "ms"
    warehouse_service._apply_color_translation_fallback(payload, language)
    colors_after = [
        str(val.get("attrValue") or "")
        for prop in (payload.get("skuPropertyList") or [])
        if isinstance(prop, dict)
        and str(prop.get("attrId") or prop.get("propId") or "") in {"100000"}
        or str(prop.get("attrName") or prop.get("propName") or "").strip().casefold() in {"颜色", "色彩", "color", "colour", "warna"}  # noqa: E501
        for val in (prop.get("attrValueList") or [])
        if isinstance(val, dict)
    ]
    product.payload = payload
    product.sku_properties = product_service.sku_properties(payload)
    from core.utils import now_ts
    product.updated_at = now_ts()
    if operator is not None:
        product.operator_id = getattr(operator, "id", None) or operator
    db.flush()
    db.commit()
    return {"ok": True, "language": language, "colorsAfter": colors_after}
@router.post("/automation-results/delete", summary="删除自动化结果记录",
             dependencies=[require_permission("process")])
def delete_automation_results(payload: AutomationResultsImportRequest,
                              db: DbSession, operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    with audit_service.guard(db, operator=operator,
                             action="warehouse.automation_results.delete",
                             target_kind="product", target_id=""):
        result = warehouse_service.delete_automation_results(db, payload.ids)
        db.commit()
    audit_service.record(
        db, operator=operator, action="warehouse.automation_results.delete",
        target_kind="product", target_id="batch",
        detail={"batchSize": result["deleted"]})
    db.commit()
    return result
@router.post("/batch-category", summary="批量改类目 / 分组（单事务）",
             dependencies=[require_permission("process")])
def batch_category(payload: BatchCategoryRequest, db: DbSession,
                   operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    body = payload.model_dump(exclude_unset=True, by_alias=False)
    set_category = "categoryId" in body or "cid" in body
    set_group = "groupId" in body
    if not (set_category or set_group):
        raise errors.validation(
            "至少提供一个目标字段（categoryId / cid / groupId）")
    with audit_service.guard(db, operator=operator, action="warehouse.batch_category",
                             target_kind="product",
                             target_id=str(payload.ids[0]) if payload.ids else ""):
        result = warehouse_service.batch_category(
            db, ids=payload.ids, category_id=body.get("categoryId"),
            cid=body.get("cid"), name=body.get("name"),
            group_id=body.get("groupId"), set_category=set_category,
            set_group=set_group,
            operator_id=getattr(operator, "id", None))
    for ident in (payload.ids or []):
        audit_service.record(
            db, operator=operator, action="warehouse.batch_category", target_kind="product",
            target_id=str(ident), detail={"fields": sorted(body),
                                          "batchSize": len(payload.ids or [])})
    db.commit()
    return result
class TransformRequest(CamelModel):
    ids: list[str] = Field(default_factory=list)
    title: str | None = None
    removeTitleWords: list[str] = Field(default_factory=list)
    useWordLibrary: bool = False
    priceMultiplier: str | float | None = None
    targetPrice: str | float | None = None
    targetPriceIncludeVat: str | float | None = None
    removeImageIndexes: list[int] = Field(default_factory=list)
    removeImageUrls: list[str] = Field(default_factory=list)
    dryRun: bool = True
@router.post("/transform", summary="批量变换：改价 / 删图 / 清标题（默认只预览不写库）")
def transform(payload: TransformRequest, db: DbSession,
              operator: OperatorDep) -> dict[str, Any]:
    if not payload.dryRun:
        operator_service.require_role(operator, "process")
        require_writable(db)
    if not payload.ids:
        raise errors.validation("请先选择商品", field="ids")
    if (payload.priceMultiplier is not None and payload.targetPrice is not None):
        raise errors.validation("倍数与目标价不能同时使用", field="priceMultiplier")
    wanted = [str(item).strip() for item in payload.ids if str(item).strip()]
    if not wanted:
        raise errors.validation("请先选择商品", field="ids")
    from services import transform_service, word_service
    title_words = None
    if payload.useWordLibrary:
        library = word_service.library(db)
        title_words = {"remove": list(library.get("remove") or []),
                       "review": list(library.get("review") or [])}
    items: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    changed_total = 0
    for index, ident in enumerate(wanted):
        try:
            product = warehouse_service.resolve_product(db, ident)
        except errors.AppError as exc:
            warnings.append({"index": index, "id": ident, "code": exc.code,
                             "message": exc.message})
            continue
        warehouse_service._assert_member_product_access(db, product, operator.id)
        current = product.payload if isinstance(product.payload, dict) else {}
        if not current:
            warnings.append({"index": index, "id": ident, "code": "EMPTY_PAYLOAD",
                             "message": "这件商品没有可用的详情数据，已跳过"})
            continue
        try:
            result, report = transform_service.transform_item(
                current,
                title=payload.title,
                remove_title_words=payload.removeTitleWords,
                title_words=title_words,
                price_multiplier=payload.priceMultiplier,
                target_price=payload.targetPrice,
                target_price_include_vat=payload.targetPriceIncludeVat,
                remove_image_indexes=payload.removeImageIndexes,
                remove_image_urls=payload.removeImageUrls,
            )
        except transform_service.TransformError as exc:
            warnings.append({"index": index, "id": ident, "code": "TRANSFORM_INVALID",
                             "message": str(exc)})
            continue
        changed_total += int(bool(report.get("changed")))
        if report.get("changed") and not payload.dryRun:
            warehouse_service.apply_transformed_payload(db, product, result, report)
        items.append({
            "index": index,
            "id": product.id,
            "warehouseId": product.warehouse_key,
            "warehouseKey": product.warehouse_key,
            "title": result.get("title") or "",
            "report": report,
            "applied": bool(report.get("changed")) and not payload.dryRun,
        })
    if not payload.dryRun:
        db.commit()
        applied = [item for item in items if item["applied"]]
        audit_service.record(
            db, operator=operator, action="warehouse.transform",
            target_kind="product",
            target_id=str(applied[0]["warehouseKey"]) if applied else "",
            detail={"changedCount": changed_total,
                    "requested": len(wanted),
                    "fields": sorted(
                        name for name in ("title", "priceMultiplier", "targetPrice",
                                          "targetPriceIncludeVat",
                                          "removeImageIndexes", "removeImageUrls")
                        if getattr(payload, name) not in (None, "", []))})
        for item in applied:
            audit_service.record(
                db, operator=operator, action="warehouse.transform",
                target_kind="product", target_id=str(item["warehouseKey"]),
                detail={"changed": (item["report"] or {}).get("changed") or [],
                        "batchSize": len(applied)})
        db.commit()
    return {
        "dryRun": bool(payload.dryRun),
        "items": items,
        "total": len(items),
        "changedCount": changed_total,
        "warnings": warnings,
    }
@router.post("/batch-delete", summary="批量软删除",
             dependencies=[require_permission("process")])
def batch_delete(payload: BatchDeleteRequest, db: DbSession,
                 operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    with audit_service.guard(db, operator=operator, action="warehouse.delete",
                             target_kind="product",
                             target_id=str(payload.ids[0]) if payload.ids else ""):
        result = warehouse_service.batch_delete(db, payload.ids)
    db.commit()
    for ident in (payload.ids or []):
        audit_service.record(db, operator=operator, action="warehouse.delete",
                             target_kind="product", target_id=str(ident),
                             detail={"batchSize": len(payload.ids or [])})
    db.commit()
    return result
@router.post("/pre-save-gate", summary="入仓前闸门检查（只读：不写库、不改妙手）")
def pre_save_gate(payload: PreSaveGateRequest, db: DbSession,
                  operator: OperatorDep,
                  credentials: CredentialsHeader = None) -> dict[str, Any]:
    from services import gate_service
    info, identity = gate_service.load_info(
        db, warehouse_id=payload.warehouseId,
        detail_id=payload.detailId, shop_id=payload.shopId,
        operator_id=operator.id)
    result = gate_service.pre_save_gate(
        db, info,
        allow_title_review=payload.allowTitleReview is True,
        allow_image_review=payload.allowImageReview is True,
        skip_images=payload.skipImages is True,
        retry_ocr=payload.retryOcr is True,
    )
    return {**result, "identity": identity}
@router.post("/confirm-save", summary="两阶段保存：核对过 payloadHash 后再真正入仓",
             dependencies=[require_permission("process")])
def confirm_save(payload: ConfirmSaveRequest, db: DbSession,
                 operator: OperatorDep,
                 credentials: CredentialsHeader = None) -> dict[str, Any]:
    require_writable(db)
    from core.utils import product_key
    audit_target = product_key(payload.detailId, payload.shopId)
    if payload.confirm is not True:
        raise errors.validation("请先核对完整商品数据并确认保存", field="confirm")
    expected = str(payload.payloadHash or "").strip()
    if not expected:
        raise errors.validation("缺少 payloadHash：请先预览并核对", field="payloadHash")
    from services import account_service, warehouse_service
    account = account_service.resolve_account(db, payload.accountId, credentials)
    account_id = account.id if account else None
    with audit_service.guard(db, operator=operator, action="warehouse.import",
                             target_kind="product", target_id=audit_target,
                             account_id=account_id, shop_id=payload.shopId):
        client = account_service.account_client(account)
        try:
            preview = warehouse_service.save_from_collect_box(
                db, account, client,
                detail_id=payload.detailId, shop_id=payload.shopId,
                language=payload.language or "",
                group_id=payload.groupId,
                price_template=payload.template,
                exchange_rate=payload.exchangeRate,
                enforce_pre_save=False,
                allow_title_review=payload.allowTitleReview is True,
                allow_image_review=payload.allowImageReview is True,
                skip_image_review=payload.skipImageReview is True,
                operator_id=getattr(operator, "id", None),
            )
            actual = str((preview.get("payloadReview") or {}).get("payloadHash") or "")
            if actual != expected:
                raise errors.AppError(
                    "PAYLOAD_CHANGED",
                    "待保存的商品数据已变化，请重新核对完整内容后再保存",
                    status=409,
                    details={"expected": expected[:16], "actual": actual[:16],
                             "reason": "核对之后商品内容被改动"
                                       "（图片翻译完成、上游被修改或模板变了）"},
                )
        finally:
            client.close()
        client = account_service.account_client(account)
        try:
            product = warehouse_service.save_from_collect_box(
                db, account, client,
                detail_id=payload.detailId, shop_id=payload.shopId,
                language=payload.language or "",
                group_id=payload.groupId,
                price_template=payload.template,
                exchange_rate=payload.exchangeRate,
                enforce_pre_save=True,
                allow_title_review=payload.allowTitleReview is True,
                allow_image_review=payload.allowImageReview is True,
                skip_image_review=payload.skipImageReview is True,
                operator_id=getattr(operator, "id", None),
            )
        finally:
            client.close()
    audit_service.record(db, operator=operator, action="warehouse.import",
                         target_kind="product", target_id=audit_target,
                         account_id=account_id, shop_id=payload.shopId,
                         detail={"payloadHash": expected[:16],
                                 "template": payload.template or ""})
    db.commit()
    return {"saved": True, "payloadHash": expected, "product": product}
def _preview_template(db: Session, name: Any, *,
                      operator_id: int | None = None) -> dict[str, Any]:
    wanted = str(name or "").strip()
    if not wanted:
        raise errors.AppError(errors.TEMPLATE_INVALID, "请先选择定价模板",
                              status=422, details={"field": "template"})
    raw = setting_service.price_templates(
        db, operator_id=operator_id).get(wanted)
    if not raw:
        raise errors.AppError(errors.TEMPLATE_INVALID, f"定价模板「{wanted}」不存在",
                              status=422, details={"field": "template"})
    try:
        return price_template.normalize_template(raw)
    except price_template.PriceTemplateError as exc:
        raise errors.AppError(errors.TEMPLATE_INVALID, f"定价模板不可用：{exc}",
                              status=422, details={"field": "template"}) from None
def _preview_ident(item: PricePreviewItem) -> str:
    for candidate in (item.warehouseId, item.key):
        text = str(candidate or "").strip()
        if text:
            return text
    detail_id = str(item.detailId or "").strip()
    shop_id = str(item.shopId or "").strip()
    if detail_id and shop_id:
        return f"{detail_id}:{shop_id}"
    return ""
def _sku_range(info: Mapping[str, Any], field: str) -> tuple[float | None, float | None]:
    values: list[float] = []
    for sku in product_service.active_skus(info).values():
        number = to_decimal(sku.get(field))
        if number is not None and number > 0:
            values.append(float(number))
    if not values:
        return None, None
    return min(values), max(values)
def _preview_warning(index: int, item: PricePreviewItem, code: str, message: str,
                     product: Any = None) -> dict[str, Any]:
    return {
        "index": index,
        "warehouseId": (str(product.id) if product is not None
                        else (item.warehouseId or item.key)),
        "detailId": product.detail_id if product is not None else item.detailId,
        "code": code,
        "message": message,
    }
def _preview_one(db: Session, index: int, item: PricePreviewItem,
                 template: Mapping[str, Any], rate: Any, *,
                 operator_id: int | None = None
                 ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    ident = _preview_ident(item)
    if not ident:
        return None, _preview_warning(
            index, item, "INVALID_ITEM",
            "必须给 warehouseId / key，或 detailId + shopId 配对")
    try:
        product = warehouse_service.resolve_product(db, ident)
    except errors.AppError as exc:
        if exc.code != errors.NOT_FOUND:
            raise
        return None, _preview_warning(index, item, "NOT_FOUND", exc.message)
    warehouse_service._assert_member_product_access(db, product, operator_id)
    payload = product.payload if isinstance(product.payload, dict) else {}
    if not payload:
        return None, _preview_warning(
            index, item, "NO_PAYLOAD",
            f"商品 {ident} 没有本地详情（payload 为空），无法试算", product)
    try:
        priced, report = price_template.apply_template(payload, template, rate=rate)
    except price_template.PriceTemplateError as exc:
        return None, _preview_warning(
            index, item, "PRICE_UNAVAILABLE",
            f"商品 {ident} 无法按模板算价：{exc}", product)
    samples = report.get("samples") or []
    sample = samples[0] if samples else {}
    calculation = sample.get("calculation") or {}
    currency = str(calculation.get("currency") or "MYR")
    purchase_min, purchase_max = product_service.purchase_range(payload)
    before_min, before_max = _sku_range(payload, "price")
    after_min, after_max = _sku_range(priced, "price")
    return {
        "warehouseId": str(product.id),
        "warehouseKey": product.warehouse_key,
        "title": product.title or "",
        "detailId": product.detail_id,
        "shopId": product.shop_id,
        "purchasePrice": {
            "min": money(purchase_min),
            "max": money(purchase_max),
            "currency": "CNY",
        },
        "priceBefore": {
            "min": money(before_min),
            "max": money(before_max),
            "currency": currency,
        },
        "priceAfter": {
            "min": money(after_min),
            "max": money(after_max),
            "currency": currency,
        },
        "currency": currency,
        "templateName": template.get("name"),
        "templateApplied": True,
        "rate": report.get("rate"),
        "rateSource": report.get("rateSource") or (
            "手动填写" if rate not in (None, "") else "商品自身采购价与售价之比"),
        "weightKg": sample.get("weightKg"),
        "skuCount": report.get("skuCount"),
        "changedCount": report.get("changedCount"),
        "calculation": calculation,
    }, None
IMAGE_PATCH_MAX_MAIN = 20
NOTES_MAX_LENGTH = 100000
def _patch_image_urls(values: list[str]) -> list[str]:
    if len(values) > IMAGE_PATCH_MAX_MAIN:
        raise errors.validation(
            f"主图最多 {IMAGE_PATCH_MAX_MAIN} 张，收到 {len(values)} 张",
            field="imgUrls", value=len(values))
    cleaned: list[str] = []
    for index, value in enumerate(values):
        url = value.strip() if isinstance(value, str) else ""
        if not url:
            raise errors.validation(f"第 {index + 1} 张主图地址为空", field="imgUrls",
                                    value=value)
        if not url.lower().startswith(("http://", "https://")):
            raise errors.validation(
                f"第 {index + 1} 张主图不是 http(s) 地址：{url[:120]}",
                field="imgUrls", value=url[:120])
        if url not in cleaned:
            cleaned.append(url)
    return cleaned
def _patch_sku_props(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for index, prop in enumerate(values):
        if not isinstance(prop, dict):
            raise errors.validation(f"第 {index + 1} 个 SKU 属性不是对象",
                                    field="skuPropertyList")
        if not str(prop.get("attrName") or "").strip():
            raise errors.validation(f"第 {index + 1} 个 SKU 属性缺少 attrName",
                                    field="skuPropertyList")
        entries = prop.get("attrValueList")
        if entries is not None and not isinstance(entries, list):
            raise errors.validation(
                f"第 {index + 1} 个 SKU 属性的 attrValueList 必须是数组",
                field="skuPropertyList")
    return values
@router.patch("/{ident}/images", summary="改主图 / 详情图 / SKU 属性（只改本地，不推上游）",
              dependencies=[require_permission("process")])
def patch_product_images(ident: str, payload: ProductImagesPatch,
                         db: DbSession, operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    if not payload.confirm:
        raise errors.validation("改图片需要 confirm: true", field="confirm")
    from copy import deepcopy
    body = payload.model_dump(exclude_unset=True, by_alias=False)
    body.pop("confirm", None)
    expected_revision = body.pop("expectedRevision", None)
    if not body:
        raise errors.validation("至少提供一个要修改的字段（imgUrls / notes / skuPropertyList）")
    product = warehouse_service.resolve_product(db, ident)
    warehouse_service.revision_guard(db, product, expected_revision, action="改图")
    current = product.payload if isinstance(product.payload, dict) else {}
    updated = deepcopy(current)
    changed: list[str] = []
    if "imgUrls" in body and body["imgUrls"] is not None:
        urls = _patch_image_urls(list(body["imgUrls"]))
        if updated.get("imgUrls") != urls:
            updated["imgUrls"] = urls
            changed.append("imgUrls")
    if "notes" in body and body["notes"] is not None:
        notes = body["notes"]
        if not isinstance(notes, str):
            raise errors.validation("notes 必须是字符串（详情 HTML）", field="notes")
        if len(notes) > NOTES_MAX_LENGTH:
            raise errors.validation(
                f"详情 HTML 最多 {NOTES_MAX_LENGTH} 字符，收到 {len(notes)}",
                field="notes", value=len(notes))
        if updated.get("notes") != notes:
            updated["notes"] = notes
            changed.append("notes")
    if "skuPropertyList" in body and body["skuPropertyList"] is not None:
        props = _patch_sku_props(list(body["skuPropertyList"]))
        if updated.get("skuPropertyList") != props:
            updated["skuPropertyList"] = props
            changed.append("skuPropertyList")
    if not changed:
        return {"product": warehouse_service.serialize(
            product,
            operator_name=warehouse_service.operator_names(db).get(
                product.operator_id or 0, "")), "changed": []}
    product.payload = updated
    images = product_service.main_images(updated)
    product.images = images
    product.detail_images = product_service.detail_images(updated)
    product.sku_properties = product_service.sku_properties(updated)
    if images:
        product.cover = images[0]
    elif "imgUrls" in changed:
        product.cover = ""
    product.operator_id = getattr(operator, "id", None)
    if product.automation_result and product.draft_verified_revision is not None:
        product.draft_verified_revision = int(product.revision or 0)
    db.flush()
    from core.utils import now_ts
    product.updated_at = now_ts()
    audit_service.record(db, operator=operator, action="warehouse.patch",
                         target_kind="product", target_id=ident,
                         shop_id=product.shop_id or "",
                         detail={"changed": changed})
    db.commit()
    return {"product": warehouse_service.serialize(
        product,
        operator_name=warehouse_service.operator_names(db).get(
            product.operator_id or 0, "")), "changed": changed}
