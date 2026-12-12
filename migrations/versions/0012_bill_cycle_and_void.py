"""bill cycle chosen by the owner; bills can be cancelled

- dairies.bill_cycle: JSON of bill_cycle.py (NULL = default 10-day cycle).
- bills.voided_at / voided_by: a cancelled bill stays for history and sync but no longer counts.
- The unique (customer, start, end) constraint goes: a cancelled bill must not block billing the same dates again.
  The service now refuses any *overlapping* live bill for a farmer, which also covers exact duplicates.

Revision ID: 0012
Revises: 0011
"""
import sqlalchemy as sa
from alembic import op

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("dairies") as b:
        b.add_column(sa.Column("bill_cycle", sa.Text(), nullable=True))
    with op.batch_alter_table("bills") as b:
        b.add_column(sa.Column("voided_at", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("voided_by", sa.Integer(), nullable=True))
        b.drop_constraint("uq_bill_customer_period", type_="unique")
        b.create_foreign_key("fk_bills_voided_by", "users", ["voided_by"], ["id"])
    op.create_index("ix_bills_customer_period", "bills", ["customer_id", "start_date", "end_date"])


def downgrade() -> None:
    op.drop_index("ix_bills_customer_period", "bills")
    op.execute("DELETE FROM bills WHERE voided_at IS NOT NULL")
    with op.batch_alter_table("bills") as b:
        b.drop_constraint("fk_bills_voided_by", type_="foreignkey")
        b.create_unique_constraint("uq_bill_customer_period", ["customer_id", "start_date", "end_date"])
        b.drop_column("voided_by")
        b.drop_column("voided_at")
    with op.batch_alter_table("dairies") as b:
        b.drop_column("bill_cycle")
