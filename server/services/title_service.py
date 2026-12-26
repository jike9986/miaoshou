from __future__ import annotations
import logging
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any
from sqlalchemy.orm import Session
from core import errors
from core.utils import as_id_str, now_ts
from services import warehouse_service, word_service
logger = logging.getLogger("aohuang.titles")
TITLE_MIN_LEN = 25
TITLE_MAX_LEN = 255
PREVIEW_DEFAULT_LIMIT = 50
PREVIEW_MAX_LIMIT = 200
def _find_active(db: Session, ident: Any):
    try:
        return warehouse_service.resolve_product(db, ident)
    except errors.AppError:
        return None
def require_product(db: Session, ident: Any):
    return warehouse_service.resolve_product(db, ident)
def review_hits(title: str, words: Iterable[tuple[str, str]]) -> list[str]:
    return []
_YEAR_LOOKBACK = 8
def refresh_title_years(title: str, *, current_year: int | None = None) -> tuple[str, int]:
    text = str(title or "")
    if not text:
        return text, 0
    year = current_year or datetime.now().year
    oldest = max(2000, year - _YEAR_LOOKBACK + 1)
    years = "|".join(str(oldest + i) for i in range(year - oldest))
    pattern = re.compile(rf"(?<!\d)({years})(?!\d)")
    replaced = 0
    def swap(match: re.Match[str]) -> str:
        nonlocal replaced
        replaced += 1
        return str(year)
    return pattern.sub(swap, text), replaced
def _preview_one(index: int, title: Any, words: list[tuple[str, str]],
                 refresh_years: bool = False) -> dict[str, Any]:
    original = str(title or "")
    cleaned, removed = word_service.clean_title(original, words)
    year_hits = refresh_title_years(cleaned)[1]
    if refresh_years and year_hits:
        cleaned, _ = refresh_title_years(cleaned)
    return {
        "index": index,
        "original": original,
        "cleaned": cleaned,
        "removedWords": list(removed),
        "reviewWords": review_hits(original, words),
        "staleYears": year_hits,
        "changed": cleaned != original,
    }
def normalize_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return PREVIEW_DEFAULT_LIMIT
    if value < 1:
        return PREVIEW_DEFAULT_LIMIT
    return min(value, PREVIEW_MAX_LIMIT)
def preview(db: Session, *, titles: Any = None, warehouse_ids: Any = None,
            limit: Any = None, refresh_years: bool = False,
            operator_id: int | None = None) -> dict[str, Any]:
    raw_titles = [str(item or "").strip() for item in (titles or [])
                  if str(item or "").strip()]
    raw_idents = [str(item or "").strip() for item in (warehouse_ids or [])
                  if str(item or "").strip()]
    if not raw_titles and not raw_idents:
        raise errors.validation(
            "请提供 titles 或 warehouseIds 其中之一（titles 优先）", field="titles")
    sources: list[str] = list(raw_titles)
    if not sources:
        for ident in raw_idents:
            product = _find_active(db, ident)
            if product is not None:
                warehouse_service._assert_member_product_access(
                    db, product, operator_id)
                sources.append(product.title or "")
    sources = sources[:normalize_limit(limit)]
    words = word_service.matcher(db)
    items = [_preview_one(index, title, words, refresh_years)
             for index, title in enumerate(sources)]
    changed = [item for item in items if item["changed"]]
    logger.info("标题清理预览 titles=%s warehouseIds=%s 命中改动词=%s",
                len(raw_titles), len(raw_idents), len(changed))
    return {"items": items, "total": len(items), "changedCount": len(changed)}
def _validate_title(text: str) -> str:
    if not TITLE_MIN_LEN <= len(text) <= TITLE_MAX_LEN:
        raise errors.validation(
            f"标题长度必须在 {TITLE_MIN_LEN} 到 {TITLE_MAX_LEN} 之间",
            field="title", value=len(text))
    return text
def save(db: Session, ident: Any, *, title: Any, clean: bool = False,
         auto_commit: bool = True) -> dict[str, Any]:
    product = require_product(db, ident)
    previous = str(product.title or "")
    words = word_service.matcher(db)
    text = _validate_title(str(title if title is not None else "").strip())
    removed: list[str] = []
    if clean:
        text, removed = word_service.clean_title(text, words)
        text = _validate_title(str(text or "").strip())
    if text != previous:
        product.title = text
        payload = dict(product.payload or {})
        payload["title"] = text
        product.payload = payload
        product.updated_at = now_ts()
        product.revision = int(product.revision or 0) + 1
        db.flush()
        if auto_commit:
            db.commit()
        logger.info("标题已保存（仅本地）id=%s changed=%s removed=%s",
                    product.id, True, removed)
    else:
        logger.info("标题已保存（仅本地）id=%s changed=%s removed=%s",
                    product.id, False, removed)
    return {
        "id": as_id_str(product.id),
        "detailId": product.detail_id,
        "shopId": product.shop_id or "",
        "title": str(product.title or ""),
        "previousTitle": previous,
        "changed": str(product.title or "") != previous,
        "removedWords": list(removed),
    }
