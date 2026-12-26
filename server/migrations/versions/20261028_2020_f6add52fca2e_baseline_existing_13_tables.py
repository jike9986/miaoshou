from collections.abc import Sequence
import sqlalchemy as sa
from alembic import op
revision: str = "f6add52fca2e"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
def upgrade() -> None:
    op.create_table('accounts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=64), nullable=False),
    sa.Column('app_key', sa.String(length=256), nullable=False),
    sa.Column('app_secret_enc', sa.Text(), nullable=False),
    sa.Column('secret_hint', sa.String(length=8), nullable=False),
    sa.Column('app_id_hint', sa.String(length=16), nullable=False),
    sa.Column('site', sa.String(length=8), nullable=False),
    sa.Column('is_default', sa.Boolean(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('shops', sa.Text(), nullable=False),
    sa.Column('shops_synced_at', sa.Float(), nullable=True),
    sa.Column('last_verified_at', sa.Float(), nullable=True),
    sa.Column('last_used', sa.Float(), nullable=True),
    sa.Column('created_at', sa.Float(), nullable=False),
    sa.Column('updated_at', sa.Float(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('accounts', schema=None) as batch_op:
        batch_op.create_index('ix_accounts_default', ['is_default'], unique=False)
        batch_op.create_index('ix_accounts_name', ['name'], unique=False)
        batch_op.create_index('ix_accounts_status', ['status'], unique=False)
    op.create_table('categories',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=False),
    sa.Column('cid', sa.String(length=32), nullable=False),
    sa.Column('parent_cid', sa.String(length=32), nullable=True),
    sa.Column('site', sa.String(length=8), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('name_cn', sa.String(length=255), nullable=False),
    sa.Column('path', sa.String(length=1024), nullable=False),
    sa.Column('depth', sa.Integer(), nullable=False),
    sa.Column('is_leaf', sa.Boolean(), nullable=False),
    sa.Column('sort', sa.Integer(), nullable=False),
    sa.Column('disabled', sa.Boolean(), nullable=False),
    sa.Column('aid', sa.String(length=32), nullable=True),
    sa.Column('fid', sa.String(length=32), nullable=True),
    sa.Column('synced_at', sa.Float(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('account_id', 'site', 'cid', name='uq_categories_scope')
    )
    with op.batch_alter_table('categories', schema=None) as batch_op:
        batch_op.create_index('ix_categories_cid', ['cid'], unique=False)
        batch_op.create_index('ix_categories_parent', ['parent_cid'], unique=False)
        batch_op.create_index('ix_categories_path', ['path'], unique=False)
    op.create_table('groups',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=64), nullable=False),
    sa.Column('color', sa.String(length=16), nullable=False),
    sa.Column('sort', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.Float(), nullable=False),
    sa.Column('updated_at', sa.Float(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('schedule_logs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('task_id', sa.String(length=32), nullable=False),
    sa.Column('task_name', sa.String(length=120), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('reason', sa.String(length=500), nullable=False),
    sa.Column('requested', sa.Integer(), nullable=False),
    sa.Column('selected', sa.Integer(), nullable=False),
    sa.Column('published', sa.Integer(), nullable=False),
    sa.Column('failed', sa.Integer(), nullable=False),
    sa.Column('summary', sa.String(), nullable=False),
    sa.Column('at', sa.Float(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('schedule_logs', schema=None) as batch_op:
        batch_op.create_index('ix_schedule_logs_at', ['at'], unique=False)
        batch_op.create_index('ix_schedule_logs_task', ['task_id'], unique=False)
    op.create_table('settings',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('value', sa.JSON(), nullable=False),
    sa.Column('updated_at', sa.Float(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('key')
    )
    op.create_table('violation_words',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('word', sa.String(length=64), nullable=False),
    sa.Column('normalized', sa.String(length=64), nullable=False),
    sa.Column('action', sa.String(length=8), nullable=False),
    sa.Column('source', sa.String(length=16), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.Float(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('normalized')
    )
    op.create_table('batches',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=True),
    sa.Column('shop_id', sa.String(length=32), nullable=False),
    sa.Column('detail_ids', sa.JSON(), nullable=False),
    sa.Column('current_index', sa.Integer(), nullable=False),
    sa.Column('settings', sa.JSON(), nullable=False),
    sa.Column('results', sa.JSON(), nullable=False),
    sa.Column('errors', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.Float(), nullable=False),
    sa.Column('updated_at', sa.Float(), nullable=False),
    sa.Column('finished_at', sa.Float(), nullable=True),
    sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('batches', schema=None) as batch_op:
        batch_op.create_index('ix_batches_account_status', ['account_id', 'status'], unique=False)
        batch_op.create_index('ix_batches_created', ['created_at'], unique=False)
    op.create_table('products',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('warehouse_key', sa.String(length=64), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=True),
    sa.Column('detail_id', sa.String(length=32), nullable=False),
    sa.Column('shop_id', sa.String(length=32), nullable=False),
    sa.Column('shop_name', sa.String(length=255), nullable=False),
    sa.Column('source_shop_id', sa.String(length=32), nullable=True),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('language', sa.String(length=8), nullable=False),
    sa.Column('site', sa.String(length=8), nullable=False),
    sa.Column('cover', sa.Text(), nullable=False),
    sa.Column('cid', sa.String(length=32), nullable=False),
    sa.Column('category_id', sa.Integer(), nullable=True),
    sa.Column('category_name', sa.String(length=255), nullable=False),
    sa.Column('group_id', sa.Integer(), nullable=True),
    sa.Column('group_name', sa.String(length=64), nullable=False),
    sa.Column('price_min', sa.Float(), nullable=True),
    sa.Column('price_max', sa.Float(), nullable=True),
    sa.Column('price_currency', sa.String(length=8), nullable=False),
    sa.Column('stock', sa.Integer(), nullable=False),
    sa.Column('sales_last_30', sa.Integer(), nullable=False),
    sa.Column('sku_count', sa.Integer(), nullable=False),
    sa.Column('images', sa.JSON(), nullable=False),
    sa.Column('detail_images', sa.JSON(), nullable=False),
    sa.Column('sku_properties', sa.JSON(), nullable=False),
    sa.Column('payload', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('claimed', sa.Boolean(), nullable=False),
    sa.Column('claimed_at', sa.Float(), nullable=True),
    sa.Column('claimed_shop_id', sa.String(length=32), nullable=True),
    sa.Column('collected', sa.JSON(), nullable=False),
    sa.Column('saved_at', sa.Float(), nullable=False),
    sa.Column('updated_at', sa.Float(), nullable=False),
    sa.Column('deleted_at', sa.Float(), nullable=True),
    sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['category_id'], ['categories.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['group_id'], ['groups.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('account_id', 'detail_id', 'shop_id', name='uq_products_identity'),
    sa.UniqueConstraint('warehouse_key')
    )
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.create_index('ix_products_category', ['category_id'], unique=False)
        batch_op.create_index('ix_products_group', ['group_id'], unique=False)
        batch_op.create_index('ix_products_saved', ['saved_at'], unique=False)
        batch_op.create_index('ix_products_status', ['status'], unique=False)
    op.create_table('schedules',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=True),
    sa.Column('shop_id', sa.String(length=32), nullable=False),
    sa.Column('template_name', sa.String(length=64), nullable=False),
    sa.Column('frequency', sa.String(length=16), nullable=False),
    sa.Column('days', sa.JSON(), nullable=False),
    sa.Column('day_of_month', sa.JSON(), nullable=False),
    sa.Column('start_date', sa.String(length=10), nullable=False),
    sa.Column('end_date', sa.String(length=10), nullable=False),
    sa.Column('weekdays', sa.JSON(), nullable=False),
    sa.Column('time_of_day', sa.String(length=5), nullable=False),
    sa.Column('per_run', sa.Integer(), nullable=False),
    sa.Column('claim_only', sa.Boolean(), nullable=False),
    sa.Column('last_run_date', sa.String(length=10), nullable=False),
    sa.Column('attempt_date', sa.String(length=10), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('next_due_at', sa.Float(), nullable=True),
    sa.Column('last_result', sa.JSON(), nullable=False),
    sa.Column('last_run_at', sa.Float(), nullable=True),
    sa.Column('created_at', sa.Float(), nullable=False),
    sa.Column('updated_at', sa.Float(), nullable=False),
    sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('schedules', schema=None) as batch_op:
        batch_op.create_index('ix_schedules_due', ['next_due_at', 'enabled'], unique=False)
    op.create_table('shops',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=False),
    sa.Column('shop_id', sa.String(length=32), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('site', sa.String(length=8), nullable=False),
    sa.Column('site_name', sa.String(length=32), nullable=False),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('synced_at', sa.Float(), nullable=False),
    sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('account_id', 'shop_id', name='uq_shops_account_shop')
    )
    with op.batch_alter_table('shops', schema=None) as batch_op:
        batch_op.create_index('ix_shops_account', ['account_id'], unique=False)
    op.create_table('batch_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('batch_id', sa.String(length=32), nullable=False),
    sa.Column('detail_id', sa.String(length=32), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('message', sa.Text(), nullable=False),
    sa.Column('payload_hash', sa.String(length=64), nullable=False),
    sa.Column('attempt', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.Float(), nullable=False),
    sa.Column('updated_at', sa.Float(), nullable=False),
    sa.ForeignKeyConstraint(['batch_id'], ['batches.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('batch_id', 'detail_id', name='uq_batch_items_detail')
    )
    with op.batch_alter_table('batch_items', schema=None) as batch_op:
        batch_op.create_index('ix_batch_items_batch_status', ['batch_id', 'status'], unique=False)
        batch_op.create_index('ix_batch_items_detail', ['detail_id'], unique=False)
    op.create_table('image_jobs',
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('batch_id', sa.String(length=32), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=True),
    sa.Column('detail_id', sa.String(length=32), nullable=False),
    sa.Column('source', sa.String(length=8), nullable=False),
    sa.Column('source_url', sa.Text(), nullable=False),
    sa.Column('source_sha256', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('model', sa.String(length=32), nullable=False),
    sa.Column('prompt', sa.Text(), nullable=False),
    sa.Column('size', sa.String(length=8), nullable=False),
    sa.Column('reserved_milliyuan', sa.Integer(), nullable=False),
    sa.Column('task_id', sa.String(length=128), nullable=True),
    sa.Column('upstream_status', sa.String(length=32), nullable=False),
    sa.Column('filename', sa.String(length=80), nullable=False),
    sa.Column('message', sa.Text(), nullable=False),
    sa.Column('error', sa.Text(), nullable=False),
    sa.Column('retry_of', sa.String(length=64), nullable=True),
    sa.Column('attempt', sa.Integer(), nullable=False),
    sa.Column('result_url', sa.Text(), nullable=False),
    sa.Column('public_url', sa.Text(), nullable=False),
    sa.Column('uploaded_at', sa.Float(), nullable=True),
    sa.Column('upload_error', sa.String(length=500), nullable=False),
    sa.Column('created_at', sa.Float(), nullable=False),
    sa.Column('updated_at', sa.Float(), nullable=False),
    sa.Column('ready_at', sa.Float(), nullable=True),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('image_jobs', schema=None) as batch_op:
        batch_op.create_index('ix_image_jobs_batch', ['batch_id'], unique=False)
        batch_op.create_index('ix_image_jobs_product', ['product_id'], unique=False)
        batch_op.create_index('ix_image_jobs_status_time', ['status', 'created_at'], unique=False)
    op.create_table('publish_logs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=True),
    sa.Column('product_id', sa.Integer(), nullable=True),
    sa.Column('schedule_id', sa.String(length=32), nullable=True),
    sa.Column('warehouse_key', sa.String(length=64), nullable=False),
    sa.Column('detail_id', sa.String(length=32), nullable=False),
    sa.Column('shop_id', sa.String(length=32), nullable=False),
    sa.Column('shop_name', sa.String(length=255), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('platform_item_id', sa.String(length=64), nullable=True),
    sa.Column('item_edit_url', sa.Text(), nullable=True),
    sa.Column('mode', sa.String(length=16), nullable=False),
    sa.Column('batch_id', sa.String(length=32), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('detail', sa.JSON(), nullable=False),
    sa.Column('requested_at', sa.Float(), nullable=False),
    sa.Column('last_requested_at', sa.Float(), nullable=True),
    sa.Column('finished_at', sa.Float(), nullable=True),
    sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['schedule_id'], ['schedules.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('account_id', 'detail_id', 'shop_id', name='uq_publish_logs_request')
    )
    with op.batch_alter_table('publish_logs', schema=None) as batch_op:
        batch_op.create_index('ix_publish_logs_batch', ['batch_id'], unique=False)
        batch_op.create_index('ix_publish_logs_status', ['status'], unique=False)
        batch_op.create_index('ix_publish_logs_time', ['requested_at'], unique=False)
def downgrade() -> None:
    with op.batch_alter_table('publish_logs', schema=None) as batch_op:
        batch_op.drop_index('ix_publish_logs_time')
        batch_op.drop_index('ix_publish_logs_status')
        batch_op.drop_index('ix_publish_logs_batch')
    op.drop_table('publish_logs')
    with op.batch_alter_table('image_jobs', schema=None) as batch_op:
        batch_op.drop_index('ix_image_jobs_status_time')
        batch_op.drop_index('ix_image_jobs_product')
        batch_op.drop_index('ix_image_jobs_batch')
    op.drop_table('image_jobs')
    with op.batch_alter_table('batch_items', schema=None) as batch_op:
        batch_op.drop_index('ix_batch_items_detail')
        batch_op.drop_index('ix_batch_items_batch_status')
    op.drop_table('batch_items')
    with op.batch_alter_table('shops', schema=None) as batch_op:
        batch_op.drop_index('ix_shops_account')
    op.drop_table('shops')
    with op.batch_alter_table('schedules', schema=None) as batch_op:
        batch_op.drop_index('ix_schedules_due')
    op.drop_table('schedules')
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.drop_index('ix_products_status')
        batch_op.drop_index('ix_products_saved')
        batch_op.drop_index('ix_products_group')
        batch_op.drop_index('ix_products_category')
    op.drop_table('products')
    with op.batch_alter_table('batches', schema=None) as batch_op:
        batch_op.drop_index('ix_batches_created')
        batch_op.drop_index('ix_batches_account_status')
    op.drop_table('batches')
    op.drop_table('violation_words')
    op.drop_table('settings')
    with op.batch_alter_table('schedule_logs', schema=None) as batch_op:
        batch_op.drop_index('ix_schedule_logs_task')
        batch_op.drop_index('ix_schedule_logs_at')
    op.drop_table('schedule_logs')
    op.drop_table('groups')
    with op.batch_alter_table('categories', schema=None) as batch_op:
        batch_op.drop_index('ix_categories_path')
        batch_op.drop_index('ix_categories_parent')
        batch_op.drop_index('ix_categories_cid')
    op.drop_table('categories')
    with op.batch_alter_table('accounts', schema=None) as batch_op:
        batch_op.drop_index('ix_accounts_status')
        batch_op.drop_index('ix_accounts_name')
        batch_op.drop_index('ix_accounts_default')
    op.drop_table('accounts')
