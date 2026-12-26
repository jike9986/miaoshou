from __future__ import annotations
import logging
from typing import Any
from sqlalchemy.orm import Session
from core.utils import now_ts
from db.session import SessionLocal
from models.draft_mark import DraftMark
logger = logging.getLogger(__name__)
def _norm_shop(shop_id: Any) -> str:
    return str(shop_id or "").strip()
def get_mark(db: Session, *, account_id: int, detail_id: str,
             shop_id: Any) -> DraftMark | None:
    return (db.query(DraftMark)
            .filter(DraftMark.account_id == int(account_id),
                    DraftMark.detail_id == str(detail_id),
                    DraftMark.shop_id == _norm_shop(shop_id))
            .one_or_none())
def text_already_done(db: Session, *, account_id: int, detail_id: str,
                      shop_id: Any, language: str) -> bool:
    mark = get_mark(db, account_id=account_id, detail_id=detail_id,
                    shop_id=shop_id)
    if mark is None or not mark.text_done:
        return False
    want = str(language or "").strip().lower()
    have = str(mark.text_language or "").strip().lower()
    return want == have
def image_already_done(db: Session, *, account_id: int, detail_id: str,
                       shop_id: Any, expected_total: int | None = None) -> bool:
    mark = get_mark(db, account_id=account_id, detail_id=detail_id,
                    shop_id=shop_id)
    if mark is None or not mark.image_done:
        return False
    if expected_total is None:
        return True
    return int(mark.image_total or 0) == int(expected_total)
def _upsert(db: Session, *, account_id: int, detail_id: str,
            shop_id: Any) -> DraftMark:
    mark = get_mark(db, account_id=account_id, detail_id=detail_id,
                    shop_id=shop_id)
    if mark is None:
        mark = DraftMark(account_id=int(account_id),
                         detail_id=str(detail_id),
                         shop_id=_norm_shop(shop_id))
        db.add(mark)
        db.flush()
    return mark
def _commit_in_own_session(account_id: int, detail_id: str, shop_id: Any,
                           **fields: Any) -> None:
    own = SessionLocal()
    try:
        mark = _upsert(own, account_id=account_id, detail_id=detail_id,
                       shop_id=shop_id)
        for key, value in fields.items():
            setattr(mark, key, value)
        mark.updated_at = now_ts()
        own.commit()
        logger.info("草稿标记已写入 detailId=%s shop=%s %s",
                    detail_id, _norm_shop(shop_id),
                    ", ".join(f"{k}={v}" for k, v in fields.items()))
    except Exception as exc:  # noqa: BLE001 - 标记失败不该拖垮处理
        own.rollback()
        logger.warning("草稿标记写入失败 detailId=%s：%s", detail_id, exc)
    finally:
        own.close()
def mark_text_done(*, account_id: int, detail_id: str, shop_id: Any,
                   language: str) -> None:
    _commit_in_own_session(
        account_id, detail_id, shop_id,
        text_done=True, text_at=now_ts(),
        text_language=str(language or "").strip().lower())
def mark_image_done(*, account_id: int, detail_id: str, shop_id: Any,
                    total: int) -> None:
    _commit_in_own_session(
        account_id, detail_id, shop_id,
        image_done=True, image_at=now_ts(), image_total=int(total or 0))
def clear_text(*, account_id: int, detail_id: str, shop_id: Any) -> None:
    _commit_in_own_session(
        account_id, detail_id, shop_id,
        text_done=False, text_at=None, text_language="")
def clear_image(*, account_id: int, detail_id: str, shop_id: Any) -> None:
    _commit_in_own_session(
        account_id, detail_id, shop_id,
        image_done=False, image_at=None, image_total=0)
