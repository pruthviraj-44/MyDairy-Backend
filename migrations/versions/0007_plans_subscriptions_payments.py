"""plans, subscriptions, payments, subscription history, company settings and office staff accounts

Seeds one editable placeholder plan ("Free trial", unlimited, all features) as the plan new dairies start on, and gives
every dairy that already exists a 90-day trial on it, so no live dairy turns read-only before staff can renew it.

Revision ID: 0007
Revises: 0006
"""
import json
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa
from alembic import op

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None

EXISTING_DAIRY_TRIAL_DAYS = 90


def upgrade() -> None:
    op.create_table('staff_users',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('email', sa.String(length=160), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('password_hash', sa.String(length=200), nullable=False),
        sa.Column('role', sa.String(length=20), nullable=False),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('must_change_password', sa.Boolean(), nullable=False),
        sa.Column('failed_logins', sa.Integer(), nullable=False),
        sa.Column('locked_until', sa.DateTime(), nullable=True),
        sa.Column('last_login_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint("role in ('super_admin','finance','support')", name='ck_staff_role'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email'),
    )
    plans = op.create_table('plans',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('code', sa.String(length=40), nullable=False),
        sa.Column('name_en', sa.String(length=60), nullable=False),
        sa.Column('name_mr', sa.String(length=60), nullable=False),
        sa.Column('description_en', sa.String(length=300), nullable=False),
        sa.Column('description_mr', sa.String(length=300), nullable=False),
        sa.Column('color', sa.String(length=9), nullable=False),
        sa.Column('price_monthly_paise', sa.BigInteger(), nullable=False),
        sa.Column('price_yearly_paise', sa.BigInteger(), nullable=False),
        sa.Column('trial_days', sa.Integer(), nullable=False),
        sa.Column('grace_days', sa.Integer(), nullable=False),
        sa.Column('max_collectors', sa.Integer(), nullable=True),
        sa.Column('max_customers', sa.Integer(), nullable=True),
        sa.Column('features', sa.Text(), nullable=False),
        sa.Column('visible', sa.Boolean(), nullable=False),
        sa.Column('is_default_trial', sa.Boolean(), nullable=False),
        sa.Column('sort', sa.Integer(), nullable=False),
        sa.Column('archived_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint('price_monthly_paise >= 0 and price_yearly_paise >= 0', name='ck_plan_prices'),
        sa.CheckConstraint('trial_days between 0 and 90', name='ck_plan_trial_days'),
        sa.CheckConstraint('grace_days between 0 and 30', name='ck_plan_grace_days'),
        sa.CheckConstraint('(max_collectors is null or max_collectors >= 0) and (max_customers is null or max_customers >= 0)',
                           name='ck_plan_limits'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code'),
    )
    op.create_index('uq_one_default_trial_plan', 'plans', ['is_default_trial'], unique=True,
                    sqlite_where=sa.text('is_default_trial'), postgresql_where=sa.text('is_default_trial'))
    subs = op.create_table('subscriptions',
        sa.Column('dairy_id', sa.Integer(), nullable=False),
        sa.Column('plan_id', sa.Integer(), nullable=False),
        sa.Column('cycle', sa.String(length=10), nullable=False),
        sa.Column('starts_on', sa.Date(), nullable=False),
        sa.Column('ends_on', sa.Date(), nullable=False),
        sa.Column('suspended_at', sa.DateTime(), nullable=True),
        sa.Column('suspend_reason', sa.String(length=300), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint("cycle in ('trial','monthly','yearly')", name='ck_subscription_cycle'),
        sa.ForeignKeyConstraint(['dairy_id'], ['dairies.id']),
        sa.ForeignKeyConstraint(['plan_id'], ['plans.id']),
        sa.PrimaryKeyConstraint('dairy_id'),
    )
    op.create_index('ix_subscriptions_plan_id', 'subscriptions', ['plan_id'])
    op.create_index('ix_subscriptions_ends_on', 'subscriptions', ['ends_on'])
    op.create_table('payments',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('receipt_no', sa.String(length=30), nullable=False),
        sa.Column('dairy_id', sa.Integer(), nullable=False),
        sa.Column('plan_id', sa.Integer(), nullable=False),
        sa.Column('plan_name', sa.String(length=60), nullable=False),
        sa.Column('amount_paise', sa.BigInteger(), nullable=False),
        sa.Column('months', sa.Integer(), nullable=False),
        sa.Column('period_start', sa.Date(), nullable=False),
        sa.Column('period_end', sa.Date(), nullable=False),
        sa.Column('method', sa.String(length=10), nullable=False),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('source', sa.String(length=10), nullable=False),
        sa.Column('reference', sa.String(length=60), nullable=False),
        sa.Column('note', sa.String(length=500), nullable=False),
        sa.Column('gateway_order_id', sa.String(length=80), nullable=True),
        sa.Column('gateway_payload', sa.Text(), nullable=False),
        sa.Column('recorded_by', sa.Integer(), nullable=True),
        sa.Column('paid_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint('amount_paise > 0', name='ck_payment_amount'),
        sa.CheckConstraint('months between 1 and 36', name='ck_payment_months'),
        sa.CheckConstraint('period_end >= period_start', name='ck_payment_period'),
        sa.CheckConstraint("method in ('upi','cash','bank','card')", name='ck_payment_method'),
        sa.CheckConstraint("status in ('pending','paid','failed','refunded')", name='ck_payment_status'),
        sa.CheckConstraint("source in ('manual','cashfree')", name='ck_payment_source'),
        sa.ForeignKeyConstraint(['dairy_id'], ['dairies.id']),
        sa.ForeignKeyConstraint(['plan_id'], ['plans.id']),
        sa.ForeignKeyConstraint(['recorded_by'], ['staff_users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('receipt_no'),
        sa.UniqueConstraint('gateway_order_id'),
    )
    op.create_index('ix_payments_dairy_id', 'payments', ['dairy_id'])
    op.create_index('ix_payments_created', 'payments', ['created_at'])
    events = op.create_table('subscription_events',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('dairy_id', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=30), nullable=False),
        sa.Column('details', sa.Text(), nullable=False),
        sa.Column('staff_id', sa.Integer(), nullable=True),
        sa.Column('payment_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['dairy_id'], ['dairies.id']),
        sa.ForeignKeyConstraint(['staff_id'], ['staff_users.id']),
        sa.ForeignKeyConstraint(['payment_id'], ['payments.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_subscription_events_dairy_id', 'subscription_events', ['dairy_id'])
    settings = op.create_table('company_settings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('company_name', sa.String(length=160), nullable=False),
        sa.Column('support_phone', sa.String(length=20), nullable=False),
        sa.Column('support_email', sa.String(length=160), nullable=False),
        sa.Column('address', sa.String(length=300), nullable=False),
        sa.Column('upi_id', sa.String(length=80), nullable=False),
        sa.Column('gstin', sa.String(length=15), nullable=False),
        sa.Column('receipt_prefix', sa.String(length=20), nullable=False),
        sa.Column('next_receipt_no', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = (now + timedelta(hours=5, minutes=30)).date()  # India date
    op.bulk_insert(settings, [{"id": 1, "company_name": "", "support_phone": "", "support_email": "", "address": "", "upi_id": "",
                               "gstin": "", "receipt_prefix": "MD-", "next_receipt_no": 1, "updated_at": now}])
    op.bulk_insert(plans, [{
        "id": 1, "code": "trial", "name_en": "Free trial", "name_mr": "मोफत चाचणी", "description_en": "", "description_mr": "",
        "color": "", "price_monthly_paise": 0, "price_yearly_paise": 0, "trial_days": 14, "grace_days": 7,
        "max_collectors": None, "max_customers": None, "features": json.dumps(["bills", "cattle_feed", "analytics"]),
        "visible": True, "is_default_trial": True, "sort": 0, "archived_at": None, "created_at": now, "updated_at": now,
    }])
    dairy_ids = [r[0] for r in op.get_bind().execute(sa.text("SELECT id FROM dairies")).fetchall()]
    if dairy_ids:
        ends = today + timedelta(days=EXISTING_DAIRY_TRIAL_DAYS - 1)
        op.bulk_insert(subs, [{"dairy_id": d, "plan_id": 1, "cycle": "trial", "starts_on": today, "ends_on": ends,
                               "suspended_at": None, "suspend_reason": "", "updated_at": now} for d in dairy_ids])
        op.bulk_insert(events, [{"dairy_id": d, "kind": "trial_started", "details": json.dumps({"days": EXISTING_DAIRY_TRIAL_DAYS,
                                 "reason": "existing dairy"}), "staff_id": None, "payment_id": None, "created_at": now} for d in dairy_ids])
    if op.get_bind().dialect.name == "postgresql":  # explicit id 1 above: move the sequence past it
        op.execute("SELECT setval(pg_get_serial_sequence('plans', 'id'), (SELECT MAX(id) FROM plans))")


def downgrade() -> None:
    op.drop_table('company_settings')
    op.drop_index('ix_subscription_events_dairy_id', table_name='subscription_events')
    op.drop_table('subscription_events')
    op.drop_index('ix_payments_created', table_name='payments')
    op.drop_index('ix_payments_dairy_id', table_name='payments')
    op.drop_table('payments')
    op.drop_index('ix_subscriptions_ends_on', table_name='subscriptions')
    op.drop_index('ix_subscriptions_plan_id', table_name='subscriptions')
    op.drop_table('subscriptions')
    op.drop_index('uq_one_default_trial_plan', table_name='plans')
    op.drop_table('plans')
    op.drop_table('staff_users')
