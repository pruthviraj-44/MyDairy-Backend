"""private kapat and festival bonus balance (owner only)

- kapat_rates: the owner's kapat rate from a date on (₹ per litre or % of the milk amount). A change is a new row.
- kapat_entries: each farmer's private bonus balance: kapat set aside from a collection, taken back when the collection
  is deleted, and bonus paid out. Kept apart from ledger_entries, so the farmer's balance and bills never include it.

Revision ID: 0014
Revises: 0013
"""
import sqlalchemy as sa
from alembic import op

revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "kapat_rates",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("dairy_id", sa.Integer(), sa.ForeignKey("dairies.id"), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("value", sa.Integer(), nullable=False),
        sa.Column("from_date", sa.Date(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("rev", sa.BigInteger(), nullable=False, server_default="0"),
        sa.CheckConstraint("kind in ('per_litre','percent')", name="ck_kapat_rate_kind"),
        sa.CheckConstraint("value >= 0", name="ck_kapat_rate_value"),
    )
    op.create_index("ix_kapat_rates_dairy_from", "kapat_rates", ["dairy_id", "from_date"])
    op.create_index("ix_kapat_rates_dairy_rev", "kapat_rates", ["dairy_id", "rev"])
    op.create_table(
        "kapat_entries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("dairy_id", sa.Integer(), sa.ForeignKey("dairies.id"), nullable=False),
        sa.Column("customer_id", sa.String(36), sa.ForeignKey("customers.id"), nullable=False),
        sa.Column("type", sa.String(12), nullable=False),
        sa.Column("amount_paise", sa.BigInteger(), nullable=False),
        sa.Column("collection_id", sa.String(36), sa.ForeignKey("collections.id"), nullable=True),
        sa.Column("qty", sa.Float(), nullable=False, server_default="0"),
        sa.Column("rate_kind", sa.String(10), nullable=False, server_default=""),
        sa.Column("rate_value", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("note", sa.String(120), nullable=False, server_default=""),
        sa.Column("txn_date", sa.Date(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("client_created_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("rev", sa.BigInteger(), nullable=False, server_default="0"),
        sa.CheckConstraint("type in ('kapat','kapat_void','bonus')", name="ck_kapat_type"),
        sa.UniqueConstraint("collection_id", "type", name="uq_kapat_collection_type"),
    )
    op.create_index("ix_kapat_dairy_rev", "kapat_entries", ["dairy_id", "rev"])
    op.create_index("ix_kapat_customer", "kapat_entries", ["customer_id", "txn_date"])


def downgrade() -> None:
    op.drop_index("ix_kapat_customer", "kapat_entries")
    op.drop_index("ix_kapat_dairy_rev", "kapat_entries")
    op.drop_table("kapat_entries")
    op.drop_index("ix_kapat_rates_dairy_rev", "kapat_rates")
    op.drop_index("ix_kapat_rates_dairy_from", "kapat_rates")
    op.drop_table("kapat_rates")
