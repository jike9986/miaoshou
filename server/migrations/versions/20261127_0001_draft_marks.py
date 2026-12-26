from collections.abc import Sequence
import sqlalchemy as sa
from alembic import op
revision: str = "20261127_0001"
down_revision: str | None = "20261119_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
def upgrade() -> None:
    op.create_table(
        "draft_marks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("detail_id", sa.String(length=32), nullable=False),
        sa.Column("shop_id", sa.String(length=32), nullable=False,
                  server_default=""),
        sa.Column("text_done", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column("text_at", sa.Float(), nullable=True),
        sa.Column("text_language", sa.String(length=16), nullable=False,
                  server_default=""),
        sa.Column("image_done", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column("image_at", sa.Float(), nullable=True),
        sa.Column("image_total", sa.Integer(), nullable=False,
                  server_default="0"),
        sa.Column("created_at", sa.Float(), nullable=True),
        sa.Column("updated_at", sa.Float(), nullable=True),
        sa.UniqueConstraint("account_id", "detail_id", "shop_id",
                            name="uq_draft_marks_identity"),
    )
    op.create_index("ix_draft_marks_lookup", "draft_marks",
                    ["account_id", "detail_id", "shop_id"])
def downgrade() -> None:
    op.drop_index("ix_draft_marks_lookup", table_name="draft_marks")
    op.drop_table("draft_marks")
