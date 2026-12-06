"""office staff sign-in sessions and activity log; a phone number is unique only among active users

A Milk Collector who is deactivated keeps their user row (their name stays on the collections they entered), and their
number is free to be added by another dairy, which creates a new user row.

Revision ID: 0008
Revises: 0007
"""
import sqlalchemy as sa
from alembic import op

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None

USERS_COLUMNS = "id, phone, name, role, dairy_id, active, language, created_at, updated_at"


def _rebuild_users_sqlite(phone_unique: bool) -> None:
    """SQLite cannot drop a table's UNIQUE: build the new table beside the old one, copy, swap (as in 0006)."""
    op.execute("PRAGMA foreign_keys=OFF")
    op.execute(f"""CREATE TABLE users_new (
        id INTEGER NOT NULL, phone VARCHAR(13) NOT NULL, name VARCHAR(120) NOT NULL, role VARCHAR(20) NOT NULL,
        dairy_id INTEGER, active BOOLEAN NOT NULL, language VARCHAR(5) NOT NULL, created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        CONSTRAINT ck_users_role CHECK (role in ('admin','milk_collector')),
        FOREIGN KEY(dairy_id) REFERENCES dairies (id), PRIMARY KEY (id){', UNIQUE (phone)' if phone_unique else ''})""")
    op.execute(f"INSERT INTO users_new ({USERS_COLUMNS}) SELECT {USERS_COLUMNS} FROM users")
    op.execute("DROP TABLE users")
    op.execute("ALTER TABLE users_new RENAME TO users")
    op.execute("CREATE INDEX ix_users_dairy_id ON users (dairy_id)")
    op.execute("CREATE UNIQUE INDEX uq_one_admin_per_dairy ON users (dairy_id) WHERE role = 'admin'")
    op.execute("PRAGMA foreign_keys=ON")


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        _rebuild_users_sqlite(phone_unique=False)
    else:
        op.drop_constraint('users_phone_key', 'users', type_='unique')
    op.create_index('ix_users_phone', 'users', ['phone'])
    op.create_index('uq_users_phone_active', 'users', ['phone'], unique=True,
                    sqlite_where=sa.text('active'), postgresql_where=sa.text('active'))

    op.create_table('staff_sessions',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('staff_id', sa.Integer(), nullable=False),
        sa.Column('digest', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('ip', sa.String(length=45), nullable=False),
        sa.Column('user_agent', sa.String(length=200), nullable=False),
        sa.Column('revoked_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['staff_id'], ['staff_users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('digest'),
    )
    op.create_index('ix_staff_sessions_staff_id', 'staff_sessions', ['staff_id'])
    op.create_table('audit_log',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('staff_id', sa.Integer(), nullable=True),
        sa.Column('action', sa.String(length=40), nullable=False),
        sa.Column('dairy_id', sa.Integer(), nullable=True),
        sa.Column('target_type', sa.String(length=20), nullable=False),
        sa.Column('target_id', sa.String(length=40), nullable=False),
        sa.Column('summary', sa.String(length=300), nullable=False),
        sa.Column('details', sa.Text(), nullable=False),
        sa.Column('ip', sa.String(length=45), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['staff_id'], ['staff_users.id']),
        sa.ForeignKeyConstraint(['dairy_id'], ['dairies.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_audit_log_created_at', 'audit_log', ['created_at'])
    op.create_index('ix_audit_log_dairy_id', 'audit_log', ['dairy_id'])
    op.create_index('ix_audit_log_staff_id', 'audit_log', ['staff_id'])


def downgrade() -> None:
    op.drop_index('ix_audit_log_staff_id', table_name='audit_log')
    op.drop_index('ix_audit_log_dairy_id', table_name='audit_log')
    op.drop_index('ix_audit_log_created_at', table_name='audit_log')
    op.drop_table('audit_log')
    op.drop_index('ix_staff_sessions_staff_id', table_name='staff_sessions')
    op.drop_table('staff_sessions')
    # Going back needs one row per number. If a deactivated collector's number was added again by another dairy, two
    # rows share it and the downgrade stops with a unique-constraint error rather than delete either row's history.
    op.drop_index('uq_users_phone_active', table_name='users')
    op.drop_index('ix_users_phone', table_name='users')
    if op.get_bind().dialect.name == "sqlite":
        _rebuild_users_sqlite(phone_unique=True)
    else:
        op.create_unique_constraint('users_phone_key', 'users', ['phone'])
