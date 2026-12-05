"""collection receipt (WhatsApp / SMS sent to the farmer)

Revision ID: 0004
Revises: 0003
"""
from alembic import op
import sqlalchemy as sa


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Plain ADD COLUMN: works on SQLite and PostgreSQL without a table rebuild. Existing rows: no receipt sent.
    op.add_column('collections', sa.Column('receipt_channel', sa.String(length=10), server_default='', nullable=False))
    op.add_column('collections', sa.Column('receipt_sent_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('collections', schema=None, recreate='always') as batch_op:
        batch_op.drop_column('receipt_sent_at')
        batch_op.drop_column('receipt_channel')
