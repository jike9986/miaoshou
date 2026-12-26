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
    op.create_index(
        "ix_batch_items_carrier",
        "batch_items",
        ["batch_id", "carrier_id"],
    )
def downgrade() -> None:
    op.drop_index("ix_batch_items_carrier", table_name="batch_items")
    op.drop_column("batch_items", "carrier_stage")
    op.drop_column("batch_items", "carrier_id")