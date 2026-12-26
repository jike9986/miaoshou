from __future__ import annotations
from typing import Any
from sqlalchemy import JSON, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column
from core.utils import now_ts
from db.session import Base
class PublishLog(Base):
    __tablename__ = "publish_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL")
    )
    product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL")
    )
    schedule_id: Mapped[str | None] = mapped_column(
        ForeignKey("schedules.id", ondelete="SET NULL")
    )
    warehouse_key: Mapped[str] = mapped_column(String(64), default="")
    detail_id: Mapped[str] = mapped_column(String(32), default="")
    shop_id: Mapped[str] = mapped_column(String(32), default="")
    shop_name: Mapped[str] = mapped_column(String(255), default="")
    title: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="processing")
    reason: Mapped[str] = mapped_column(Text, default="")
    platform_item_id: Mapped[str | None] = mapped_column(String(64))
    item_edit_url: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(16), default="direct")
    batch_id: Mapped[str] = mapped_column(String(32), default="")
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    requested_at: Mapped[float] = mapped_column(Float, default=now_ts)
    last_requested_at: Mapped[float | None] = mapped_column(Float)
    finished_at: Mapped[float | None] = mapped_column(Float)
    operator_id: Mapped[int | None] = mapped_column(Integer)
    __table_args__ = (
        Index("uq_publish_logs_request_owner",
              "account_id", "detail_id", "shop_id", "operator_id",
              unique=True,
              sqlite_where=text("operator_id IS NOT NULL"),
              postgresql_where=text("operator_id IS NOT NULL")),
        Index("uq_publish_logs_request_unowned",
              "account_id", "detail_id", "shop_id",
              unique=True,
              sqlite_where=text("operator_id IS NULL"),
              postgresql_where=text("operator_id IS NULL")),
        Index("ix_publish_logs_time", "requested_at"),
        Index("ix_publish_logs_status", "status"),
        Index("ix_publish_logs_batch", "batch_id"),
    )
