from __future__ import annotations
from sqlalchemy import Float, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from core.utils import now_ts
from db.session import Base
class ViolationWord(Base):
    __tablename__ = "violation_words"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    word: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    action: Mapped[str] = mapped_column(String(8), default="remove")
    source: Mapped[str] = mapped_column(String(16), default="manual")
    site_scope: Mapped[str | None] = mapped_column(String(8), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    rule_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[float] = mapped_column(Float, default=now_ts)
