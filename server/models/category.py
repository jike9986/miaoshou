from __future__ import annotations
from sqlalchemy import Float, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from core.utils import now_ts
from db.session import Base
class Category(Base):
    __tablename__ = "categories"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cid: Mapped[str] = mapped_column(String(32), nullable=False)
    parent_cid: Mapped[str | None] = mapped_column(String(32))
    site: Mapped[str] = mapped_column(String(8), default="MY")
    name: Mapped[str] = mapped_column(String(255), default="")
    name_cn: Mapped[str] = mapped_column(String(255), default="")
    path: Mapped[str] = mapped_column(String(1024), default="")
    depth: Mapped[int] = mapped_column(Integer, default=0)
    is_leaf: Mapped[bool] = mapped_column(default=False)
    sort: Mapped[int] = mapped_column(Integer, default=0)
    disabled: Mapped[bool] = mapped_column(default=False)
    aid: Mapped[str | None] = mapped_column(String(32))
    fid: Mapped[str | None] = mapped_column(String(32))
    synced_at: Mapped[float] = mapped_column(Float, default=now_ts)
    __table_args__ = (
        UniqueConstraint("account_id", "site", "cid", name="uq_categories_scope"),
        Index("ix_categories_cid", "cid"),
        Index("ix_categories_parent", "parent_cid"),
        Index("ix_categories_path", "path"),
    )
