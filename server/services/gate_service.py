from __future__ import annotations
from collections.abc import Mapping
from typing import Any
from core import errors
from core.constants import MAIN_IMAGE_LIMIT
from core.utils import product_key
from models.product import Product
DETAIL_GATE_LIMIT = 24
from services import image_review_service, product_service, transform_service
TITLE_REVIEW_MESSAGE = "标题清理后仍需要人工复核，已停止保存"
IMAGE_REVIEW_MESSAGE = "主图分类需要人工复核，已停止保存"
IMAGE_ALL_REMOVED_MESSAGE = "清理后主图会全部被删掉，已停止保存"
DETAIL_IMAGE_REVIEW_MESSAGE = (
    "详情图没能完成 OCR 核验（OCR 不可用或部分图取不到），已停止保存；"
    "确认可以跳过核验请勾选「已确认图片」后重试")
def _as_item(info: Any) -> Mapping[str, Any]:
    return info if isinstance(info, Mapping) else {}
def _library(db: Any) -> dict[str, Any]:
    from services import word_service
    if db is not None:
        return word_service.library(db)
    from db.session import session_scope
    with session_scope() as session:
        return word_service.library(session)
def title_review_gate(info: Any, *, db: Any = None,
                      allow_review: bool = False) -> dict[str, Any]:
    item = _as_item(info)
    library = _library(db)
    _result, report = transform_service.transform_item(item, title_words=library)
    check = report.get("titleCheck") or {}
    review_words = [str(word) for word in (check.get("reviewWords") or []) if str(word)]
    warnings = [str(text) for text in (report.get("warnings") or [])]
    blocked = bool(review_words) and not allow_review
    return {
        "blocked": blocked,
        "reviewWords": review_words,
        "message": TITLE_REVIEW_MESSAGE if blocked else "",
        "reason": "review" if blocked else "",
        "cleanedTitle": str(check.get("after") or ""),
        "removedWords": [str(word) for word in (check.get("removedWords") or [])],
        "needsReview": bool(check.get("needsReview")),
        "warnings": warnings,
    }
def main_image_gate(info: Any, *, allow_review: bool = False,
                    limit: int = MAIN_IMAGE_LIMIT,
                    retry: bool = False) -> dict[str, Any]:
    item = _as_item(info)
    images = product_service.main_images(item, limit=limit)
    expected = min(len(images), limit)
    if not images:
        return {"blocked": False, "removeIndexes": [], "needsReview": [],
                "message": "", "reason": "", "imageCount": 0, "keptCount": 0,
                "rows": [],
                "warnings": ["商品没有可识别的主图（只认 http/https 地址），主图闸门跳过"]}
    rows = image_review_service.analyze(images, limit=limit, retry=retry)
    needs_review: list[dict[str, Any]] = []
    remove_indexes: list[int] = []
    for row in rows:
        action = str(row.get("action") or "review")
        index = int(row.get("index") or 0)
        if action == "remove":
            remove_indexes.append(index)
        if row.get("error") or action == "review":
            needs_review.append({
                "index": index,
                "url": str(row.get("url") or ""),
                "action": action,
                "reason": str(row.get("reason") or ""),
            })
    incomplete = len(rows) != expected
    warnings: list[str] = []
    if incomplete:
        warnings.append(f"主图识别只返回 {len(rows)} 行，应为 {expected} 行")
    for row in needs_review:
        warnings.append(f"第 {row['index']} 张主图待复核：{row['reason'] or row['action']}")
    removed = set(remove_indexes)
    kept = [url for index, url in enumerate(images, start=1) if index not in removed]
    if incomplete or needs_review:
        blocked = not allow_review
        message = IMAGE_REVIEW_MESSAGE if blocked else ""
        reason = "review" if blocked else ""
    elif not kept:
        blocked = True
        message = IMAGE_ALL_REMOVED_MESSAGE
        reason = "allRemoved"
    else:
        blocked, message, reason = False, "", ""
    return {
        "blocked": blocked,
        "removeIndexes": remove_indexes,
        "needsReview": needs_review,
        "message": message,
        "reason": reason,
        "imageCount": len(images),
        "keptCount": len(kept),
        "rows": rows,
        "warnings": warnings,
    }
def detail_image_gate(info: Any, *, limit: int = DETAIL_GATE_LIMIT,
                      retry: bool = False) -> dict[str, Any]:
    from services import image_review_service, pre_save_check
    notes = ""
    if isinstance(info, dict):
        notes = str(info.get("notes") or "")
    elif hasattr(info, "get"):
        notes = str(info.get("notes") or "")
    urls = pre_save_check.extract_detail_image_urls(notes)
    if not urls:
        return {"removeUrls": [], "imageCount": 0, "rows": [], "warnings": []}
    target = urls[:limit]
    warnings: list[str] = []
    if len(urls) > limit:
        warnings.append(f"详情图共 {len(urls)} 张，闸门只检查前 {limit} 张")
    try:
        rows = image_review_service.analyze(target, limit=len(target), retry=retry)
    except Exception as exc:  # noqa: BLE001
        return {"removeUrls": [], "imageCount": len(urls), "rows": [],
                "error": True,
                "warnings": [f"详情图 OCR 不可用，无法确认图是否合规：{exc}"]}
    failed = [row for row in rows if row.get("error")]
    if failed:
        return {"removeUrls": [], "imageCount": len(urls), "rows": rows,
                "error": True,
                "warnings": [f"详情图有 {len(failed)} 张 OCR 失败，无法确认是否合规"]}
    remove_urls = [str(row.get("url") or "") for row in rows
                   if str(row.get("action") or "") == "remove"]
    remove_urls = [u for u in remove_urls if u]
    if remove_urls:
        warnings.append(f"详情图检出 {len(remove_urls)} 张违规图，已自动剔除")
    return {"removeUrls": remove_urls, "imageCount": len(urls),
            "rows": rows, "warnings": warnings}
def pre_save_gate(db: Any, info: Any, *, allow_title_review: bool = False,
                  allow_image_review: bool = False, skip_images: bool = False,
                  retry_ocr: bool = False) -> dict[str, Any]:
    title = title_review_gate(info, db=db, allow_review=allow_title_review)
    if skip_images:
        images = {"blocked": False, "removeIndexes": [], "needsReview": [],
                  "message": "", "reason": "", "imageCount": 0, "keptCount": 0,
                  "rows": [], "warnings": [], "skipped": True}
        detail = {"removeUrls": [], "imageCount": 0, "rows": [], "warnings": [],
                  "skipped": True}
    else:
        images = main_image_gate(info, allow_review=allow_image_review, retry=retry_ocr)
        detail = detail_image_gate(info, retry=retry_ocr)
    blocks: list[dict[str, Any]] = []
    warnings: list[str] = []
    if title["blocked"]:
        blocks.append({"gate": "titleReview", "message": title["message"]})
    elif title["reviewWords"]:
        warnings.append("标题命中需复核词（已确认放行）：" + "、".join(title["reviewWords"]))
    if images["blocked"]:
        blocks.append({"gate": "imageReview" if images["reason"] != "allRemoved"
                       else "imageCleanup", "message": images["message"]})
    elif images["needsReview"]:
        warnings.append("主图 OCR 待复核（已确认放行）：第 "
                        + "、".join(str(row["index"]) for row in images["needsReview"])
                        + " 张")
    if (detail or {}).get("error"):
        if allow_image_review:
            warnings.append("详情图 OCR 不可用（已确认放行，图未核验）")
        else:
            blocks.append({"gate": "detailImageReview",
                           "message": DETAIL_IMAGE_REVIEW_MESSAGE})
    def _tag(prefix: str, text: Any) -> str:
        body = str(text)
        return body if body.startswith(prefix) else f"{prefix}：{body}"
    warnings.extend(_tag("标题", text) for text in title.get("warnings") or [])
    warnings.extend(_tag("主图", text) for text in images.get("warnings") or [])
    warnings.extend(_tag("详情图", text) for text in (detail or {}).get("warnings") or [])
    return {"ok": not blocks, "blocks": blocks, "warnings": warnings,
            "title": title, "images": images, "detail": detail}
def load_info(db: Any, *, warehouse_id: Any = None, detail_id: Any = None,
              shop_id: Any = None,
              operator_id: int | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    ident = str(warehouse_id or "").strip()
    if ident:
        from services import warehouse_service
        product = warehouse_service.resolve_product(db, ident)
        warehouse_service._assert_member_product_access(db, product, operator_id)
        payload = product.payload if isinstance(product.payload, dict) else {}
        if not payload:
            payload = {"title": str(product.title or ""),
                       "imgUrls": list(product.images or [])}
        return dict(payload), {"source": "warehouse", "warehouseId": str(product.id),
                               "detailId": str(product.detail_id or ""),
                               "shopId": str(product.shop_id or "")}
    detail = str(detail_id or "").strip()
    shop = str(shop_id or "").strip()
    if not detail or not shop:
        raise errors.validation(
            "请给出 warehouseId，或同时给出 detailId 与 shopId", field="warehouseId")
    key = product_key(detail, shop)
    row = (db.query(Product)
           .filter(Product.warehouse_key == key, Product.deleted_at.is_(None))
           .one_or_none())
    if row is not None:
        from services import warehouse_service
        warehouse_service._assert_member_product_access(db, row, operator_id)
        if isinstance(row.payload, dict) and row.payload:
            return dict(row.payload), {"source": "warehouse", "warehouseId": str(row.id),
                                       "detailId": detail, "shopId": shop}
    from services import account_service
    from services.miaoshou import MiaoshouError
    account, client = account_service.client_for(db)
    try:
        response = client.shop_detail(detail, shop)
    except MiaoshouError as exc:
        raise account_service.map_upstream_error(exc) from None
    finally:
        client.close()
    info = product_service.detail_block(response)["info"]
    if not info:
        raise errors.not_found(f"上游查无明细 {detail}", detailId=detail, shopId=shop)
    return dict(info), {"source": "upstream", "warehouseId": "",
                        "detailId": detail, "shopId": shop,
                        "accountId": str(account.id)}
