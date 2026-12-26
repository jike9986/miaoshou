from __future__ import annotations
from sqlalchemy import Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from core.utils import now_ts
from db.session import Base
class ImageJob(Base):
    __tablename__ = "image_jobs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(32), default="")
    product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL")
    )
    detail_id: Mapped[str] = mapped_column(String(32), default="")
    source: Mapped[str] = mapped_column(String(8), default="main")
    source_url: Mapped[str] = mapped_column(Text, default="")
    source_sha256: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default="queued")
    model: Mapped[str] = mapped_column(String(32), default="gpt-image-2")
    prompt: Mapped[str] = mapped_column(Text, default="")
    size: Mapped[str] = mapped_column(String(8), default="1:1")
    reserved_milliyuan: Mapped[int] = mapped_column(Integer, default=24)
    task_id: Mapped[str | None] = mapped_column(String(128))
    upstream_status: Mapped[str] = mapped_column(String(32), default="")
    filename: Mapped[str] = mapped_column(String(80), default="")
    message: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    retry_of: Mapped[str | None] = mapped_column(String(64))
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    result_url: Mapped[str] = mapped_column(Text, default="")
    public_url: Mapped[str] = mapped_column(Text, default="")
    uploaded_at: Mapped[float | None] = mapped_column(Float)
    upload_error: Mapped[str] = mapped_column(String(500), default="")
    operator_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[float] = mapped_column(Float, default=now_ts)
    updated_at: Mapped[float] = mapped_column(Float, default=now_ts, onupdate=now_ts)
    ready_at: Mapped[float | None] = mapped_column(Float)
    __table_args__ = (
        Index("ix_image_jobs_status_time", "status", "created_at"),
        Index("ix_image_jobs_product", "product_id"),
        Index("ix_image_jobs_batch", "batch_id"),
    )
