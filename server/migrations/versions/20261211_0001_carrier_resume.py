"""给 batch_items 加载体记录列（2026-12-11）

Revision ID: 20261211_0001_carrier_resume
Revises: 20261127_0001_draft_marks
Create Date: 2026-12-11

## 为什么加这两列

负责人要求「批次里面成功覆盖的打上标记，失败和没开始覆盖的没有标记，
下次继续任务时把前面失败的和没做完的全部弄完，没建出来的载体接着弄」。

现场事故：607 件的认领跑成 397 成功，采集箱里却有 **500 条**。
差额 103 条是「载体建出来了但覆盖失败/中断」留下的空壳 —— 之前批次表
不存载体 ID，续跑无从得知哪些已经建好，只能全部重建，采集箱越跑越脏。

两列分工：
  · carrier_id    BigInteger  上游草稿 ID（collectBoxDetailId），续跑靠它复用
  · carrier_stage String(16)  ""未建 / built已建未覆盖 / covered已覆盖成功
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261211_0001"
down_revision = "20261127_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("batch_items", sa.Column("carrier_id", sa.BigInteger(), nullable=True))
    op.add_column(
        "batch_items",
        sa.Column("carrier_stage", sa.String(length=16), nullable=False,
                  server_default=""),
    )
    # 续跑查询按 batch_id + carrier_id 过滤，建个索引
    op.create_index(
        "ix_batch_items_carrier",
        "batch_items",
        ["batch_id", "carrier_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_batch_items_carrier", table_name="batch_items")
    op.drop_column("batch_items", "carrier_stage")
    op.drop_column("batch_items", "carrier_id")