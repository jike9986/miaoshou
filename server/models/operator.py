from __future__ import annotations
from sqlalchemy import Boolean, Float, Index, Integer, String, and_, false, func
from sqlalchemy.orm import Mapped, mapped_column
from core.utils import now_ts
from db.session import Base
class Operator(Base):
    __tablename__ = "operators"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64), unique=True)
    email: Mapped[str | None] = mapped_column(String(254))
    email_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    password_hash: Mapped[str | None] = mapped_column(String(256))
    must_change_password: Mapped[bool] = mapped_column(
        default=False, server_default="0", nullable=False)
    token: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True)
    is_admin: Mapped[bool] = mapped_column(default=False)
    role: Mapped[str] = mapped_column(
        String(16), default="member", server_default="member", nullable=False)
    created_at: Mapped[float] = mapped_column(Float, default=now_ts)
    last_seen_at: Mapped[float | None] = mapped_column(Float)
    short_id: Mapped[str | None] = mapped_column(String(8), unique=True)
    multi_device: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    __table_args__ = (
        Index("ix_operators_name", "name"),
        Index("ix_operators_enabled", "enabled"),
        Index("uq_operators_email_normalized", func.lower(func.trim(email)), unique=True,
              sqlite_where=and_(email.is_not(None), func.trim(email) != ""),
              postgresql_where=and_(email.is_not(None), func.trim(email) != "")),
    )
