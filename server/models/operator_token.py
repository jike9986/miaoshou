from __future__ import annotations
from sqlalchemy import Float, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from core.utils import now_ts
from db.session import Base
class OperatorToken(Base):
    __tablename__ = "operator_tokens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    operator_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("operators.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    created_at: Mapped[float] = mapped_column(Float, default=now_ts)
    __table_args__ = (
        Index("ix_operator_tokens_operator_id", "operator_id"),
        Index("ix_operator_tokens_token_hash", "token_hash"),
    )
