"""feed, bills, and payment kind/method on the ledger

Revision ID: 0005
Revises: 0004
"""
from alembic import op
import sqlalchemy as sa


revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Plain ADD COLUMN: no table rebuild on SQLite or PostgreSQL. Existing entries keep kind '' and method ''.
    op.add_column('ledger_entries', sa.Column('kind', sa.String(length=10), server_default='', nullable=False))
    op.add_column('ledger_entries', sa.Column('method', sa.String(length=10), server_default='', nullable=False))
    op.add_column('ledger_entries', sa.Column('ref_id', sa.String(length=36), nullable=True))

    op.create_table('feed_products',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('dairy_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('category', sa.String(length=10), nullable=False),
        sa.Column('unit', sa.String(length=10), nullable=False),
        sa.Column('price_paise', sa.BigInteger(), nullable=False),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('rev', sa.BigInteger(), nullable=False),
        sa.CheckConstraint("category in ('cow','buffalo','mineral')", name='ck_feed_product_category'),
        sa.CheckConstraint("unit in ('bag','kg')", name='ck_feed_product_unit'),
        sa.CheckConstraint('price_paise >= 0', name='ck_feed_product_price'),
        sa.ForeignKeyConstraint(['dairy_id'], ['dairies.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_feed_products_dairy_rev', 'feed_products', ['dairy_id', 'rev'])

    op.create_table('feed_issues',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('dairy_id', sa.Integer(), nullable=False),
        sa.Column('customer_id', sa.String(length=36), nullable=False),
        sa.Column('product_id', sa.String(length=36), nullable=True),
        sa.Column('product_name', sa.String(length=120), nullable=False),
        sa.Column('category', sa.String(length=10), nullable=False),
        sa.Column('unit', sa.String(length=10), nullable=False),
        sa.Column('qty', sa.Float(), nullable=False),
        sa.Column('amount_paise', sa.BigInteger(), nullable=False),
        sa.Column('settlement', sa.String(length=10), nullable=False),
        sa.Column('method', sa.String(length=10), nullable=False),
        sa.Column('txn_date', sa.Date(), nullable=False),
        sa.Column('created_by', sa.Integer(), nullable=False),
        sa.Column('client_created_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('rev', sa.BigInteger(), nullable=False),
        sa.CheckConstraint('qty > 0', name='ck_feed_issue_qty'),
        sa.CheckConstraint('amount_paise > 0', name='ck_feed_issue_amount'),
        sa.CheckConstraint("settlement in ('bill','cash')", name='ck_feed_issue_settlement'),
        sa.ForeignKeyConstraint(['dairy_id'], ['dairies.id']),
        sa.ForeignKeyConstraint(['customer_id'], ['customers.id']),
        sa.ForeignKeyConstraint(['product_id'], ['feed_products.id']),
        sa.ForeignKeyConstraint(['created_by'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_feed_issues_dairy_rev', 'feed_issues', ['dairy_id', 'rev'])
    op.create_index('ix_feed_issues_customer', 'feed_issues', ['customer_id', 'txn_date'])

    op.create_table('bills',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('dairy_id', sa.Integer(), nullable=False),
        sa.Column('customer_id', sa.String(length=36), nullable=False),
        sa.Column('start_date', sa.Date(), nullable=False),
        sa.Column('end_date', sa.Date(), nullable=False),
        sa.Column('created_by', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('rev', sa.BigInteger(), nullable=False),
        sa.CheckConstraint('end_date >= start_date', name='ck_bill_period'),
        sa.ForeignKeyConstraint(['dairy_id'], ['dairies.id']),
        sa.ForeignKeyConstraint(['customer_id'], ['customers.id']),
        sa.ForeignKeyConstraint(['created_by'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('customer_id', 'start_date', 'end_date', name='uq_bill_customer_period'),
    )
    op.create_index('ix_bills_dairy_rev', 'bills', ['dairy_id', 'rev'])


def downgrade() -> None:
    op.drop_index('ix_bills_dairy_rev', table_name='bills')
    op.drop_table('bills')
    op.drop_index('ix_feed_issues_customer', table_name='feed_issues')
    op.drop_index('ix_feed_issues_dairy_rev', table_name='feed_issues')
    op.drop_table('feed_issues')
    op.drop_index('ix_feed_products_dairy_rev', table_name='feed_products')
    op.drop_table('feed_products')
    with op.batch_alter_table('ledger_entries', schema=None, recreate='always') as batch_op:
        batch_op.drop_column('ref_id')
        batch_op.drop_column('method')
        batch_op.drop_column('kind')
