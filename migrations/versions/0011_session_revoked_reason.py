"""one profile, one session: why a sign-in session ended

- refresh_sessions.revoked_reason: rotated (normal token refresh), replaced (the account signed in on another phone),
  logout, logout_all, reuse (an old token was used again: all sessions ended), deactivated. Empty on rows ended before
  this migration (those were token refreshes).

Revision ID: 0011
Revises: 0010
"""
import sqlalchemy as sa
from alembic import op

revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("refresh_sessions") as b:
        b.add_column(sa.Column("revoked_reason", sa.String(20), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("refresh_sessions") as b:
        b.drop_column("revoked_reason")
