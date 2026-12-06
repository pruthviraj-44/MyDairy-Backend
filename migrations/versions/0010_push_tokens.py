"""phone push notifications

- push_tokens: each phone's Expo push token, the user signed in on it, and the language it shows.
- notifications.pushed_at / push_count: when a notification was pushed to phones and to how many. Notifications that
  were already visible before this migration are marked as pushed, so upgrading never pushes old messages.

Revision ID: 0010
Revises: 0009
"""
import sqlalchemy as sa
from alembic import op

revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "push_tokens",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("token", sa.String(200), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("platform", sa.String(10), nullable=False, server_default="android"),
        sa.Column("lang", sa.String(5), nullable=False, server_default="en"),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("token", name="uq_push_tokens_token"),
    )
    op.create_index("ix_push_tokens_user_id", "push_tokens", ["user_id"])
    with op.batch_alter_table("notifications") as b:
        b.add_column(sa.Column("pushed_at", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("push_count", sa.Integer(), nullable=False, server_default="0"))
    op.execute("UPDATE notifications SET pushed_at = created_at WHERE seq IS NOT NULL")


def downgrade() -> None:
    with op.batch_alter_table("notifications") as b:
        b.drop_column("push_count")
        b.drop_column("pushed_at")
    op.drop_index("ix_push_tokens_user_id", table_name="push_tokens")
    op.drop_table("push_tokens")
