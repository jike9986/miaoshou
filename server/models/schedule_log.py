from __future__ import annotations
from sqlalchemy import Float, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from core.utils import now_ts
from db.session import Base
class ScheduleLog(Base):
    __tablename__ = "schedule_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[str] = mapped_column(String(32), nullable=False)
    task_name: Mapped[str] = mapped_column(String(120), default="")
    account_id: Mapped[int | None] = mapped_column(Integer)
    owner_operator_id: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="")
    reason: Mapped[str] = mapped_column(String(500), default="")
    requested: Mapped[int] = mapped_column(Integer, default=0)
    selected: Mapped[int] = mapped_column(Integer, default=0)
    published: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[str] = mapped_column(String, default="")
    at: Mapped[float] = mapped_column(Float, default=now_ts)
    __table_args__ = (
        Index("ix_schedule_logs_task", "task_id"),
        Index("ix_schedule_logs_at", "at"),
        Index("ix_schedule_logs_owner_at", "owner_operator_id", "at"),
    )
