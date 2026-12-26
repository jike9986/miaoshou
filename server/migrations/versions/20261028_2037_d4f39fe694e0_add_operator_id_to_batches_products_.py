from collections.abc import Sequence
import sqlalchemy as sa
from alembic import op
revision: str = 'd4f39fe694e0'
down_revision: str | None = 'e3079cb089af'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
def upgrade() -> None:
    with op.batch_alter_table('batches', schema=None) as batch_op:
        batch_op.add_column(sa.Column('operator_id', sa.Integer(), nullable=True))
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.add_column(sa.Column('operator_id', sa.Integer(), nullable=True))
    with op.batch_alter_table('publish_logs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('operator_id', sa.Integer(), nullable=True))
def downgrade() -> None:
    with op.batch_alter_table('publish_logs', schema=None) as batch_op:
        batch_op.drop_column('operator_id')
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.drop_column('operator_id')
    with op.batch_alter_table('batches', schema=None) as batch_op:
        batch_op.drop_column('operator_id')
