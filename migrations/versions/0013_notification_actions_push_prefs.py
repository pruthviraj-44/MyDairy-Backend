"""notification action buttons; per-phone push categories

- notifications.cta_label_en / cta_label_mr / cta_url: optional button on the notice in the app
  (https:// link, or mydairy://<screen> for a screen inside the app).
- push_tokens.muted: categories the owner turned off for phone notifications on that phone.

Revision ID: 0013
Revises: 0012
"""
import sqlalchemy as sa
from alembic import op

revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("notifications") as b:
        b.add_column(sa.Column("cta_label_en", sa.String(40), nullable=False, server_default=""))
        b.add_column(sa.Column("cta_label_mr", sa.String(40), nullable=False, server_default=""))
        b.add_column(sa.Column("cta_url", sa.String(500), nullable=False, server_default=""))
    with op.batch_alter_table("push_tokens") as b:
        b.add_column(sa.Column("muted", sa.String(100), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("push_tokens") as b:
        b.drop_column("muted")
    with op.batch_alter_table("notifications") as b:
        b.drop_column("cta_url")
        b.drop_column("cta_label_mr")
        b.drop_column("cta_label_en")
