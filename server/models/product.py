from __future__ import annotations
from typing import Any
from sqlalchemy import (
    JSON,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column
from core.utils import now_ts
from db.session import Base
class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    warehouse_key: Mapped[str] = mapped_column(String(64), nullable=False)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL")
    )
    detail_id: Mapped[str] = mapped_column(String(32), nullable=False)
    shop_id: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    shop_name: Mapped[str] = mapped_column(String(255), default="")
    source_shop_id: Mapped[str | None] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(Text, default="")
    language: Mapped[str] = mapped_column(String(8), default="ms")
    site: Mapped[str] = mapped_column(String(8), default="")
    cover: Mapped[str] = mapped_column(Text, default="")
    cid: Mapped[str] = mapped_column(String(32), default="")
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="SET NULL")
    )
    category_name: Mapped[str] = mapped_column(String(255), default="")
    group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id", ondelete="SET NULL"))
    group_name: Mapped[str] = mapped_column(String(64), default="")
    price_min: Mapped[float | None] = mapped_column(Float)
    price_max: Mapped[float | None] = mapped_column(Float)
    price_currency: Mapped[str] = mapped_column(String(8), default="CNY")
    stock: Mapped[int] = mapped_column(Integer, default=0)
    sales_last_30: Mapped[int] = mapped_column(Integer, default=0)
    sku_count: Mapped[int] = mapped_column(Integer, default=0)
    images: Mapped[list[Any]] = mapped_column(JSON, default=list)
    detail_images: Mapped[list[Any]] = mapped_column(JSON, default=list)
    sku_properties: Mapped[list[Any]] = mapped_column(JSON, default=list)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    quality_review: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="ready")
    automation_result: Mapped[bool] = mapped_column(
        default=False, server_default=false(), nullable=False)
    claimed: Mapped[bool] = mapped_column(default=False)
    claimed_at: Mapped[float | None] = mapped_column(Float)
    claimed_shop_id: Mapped[str | None] = mapped_column(String(32))
    collected: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    saved_at: Mapped[float] = mapped_column(Float, default=now_ts)
    updated_at: Mapped[float] = mapped_column(Float, default=now_ts, onupdate=now_ts)
    deleted_at: Mapped[float | None] = mapped_column(Float)
    operator_id: Mapped[int | None] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    draft_verified_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    automation_images: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    __table_args__ = (
        UniqueConstraint("account_id", "detail_id", "shop_id", name="uq_products_identity"),
        Index("ix_products_category", "category_id"),
        Index("ix_products_group", "group_id"),
        Index("ix_products_status", "status"),
        Index("ix_products_saved", "saved_at"),
    )
