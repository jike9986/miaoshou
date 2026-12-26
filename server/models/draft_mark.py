from __future__ import annotations
from sqlalchemy import Float, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from core.utils import now_ts
from db.session import Base
class DraftMark(Base):
    __tablename__ = "draft_marks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False)
    detail_id: Mapped[str] = mapped_column(String(32), nullable=False)
    shop_id: Mapped[str] = mapped_column(String(32), default="")
    text_done: Mapped[bool] = mapped_column(default=False)
    text_at: Mapped[float | None] = mapped_column(Float)
    text_language: Mapped[str] = mapped_column(String(16), default="")
    image_done: Mapped[bool] = mapped_column(default=False)
    image_at: Mapped[float | None] = mapped_column(Float)
    image_total: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float, default=now_ts)
    updated_at: Mapped[float] = mapped_column(Float, default=now_ts, onupdate=now_ts)
    __table_args__ = (
        UniqueConstraint("account_id", "detail_id", "shop_id",
                         name="uq_draft_marks_identity"),
        Index("ix_draft_marks_lookup", "account_id", "detail_id", "shop_id"),
    )
