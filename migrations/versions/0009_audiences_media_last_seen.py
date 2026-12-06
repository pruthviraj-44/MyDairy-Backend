"""ad and notification audiences, scheduled notifications, ad images, user last-seen time, plan change at renewal

- ads: audience ('all' | 'district' | 'plan' | 'dairies') with its values, an uploaded image, the staff member who made it.
- notifications: audience fixed at sending (notification_targets lists the dairies), optional scheduled time, recipient
  count, an 'offer' type, and `seq`: the number the app reads as the notification id. It is given when the notification
  becomes visible, so a scheduled one is not skipped by apps that already read newer ids. Existing rows keep seq = id.
- media: small images (ad banners) stored in the database and served at /api/v1/media/{id}.
- users.last_seen_at, subscriptions.next_plan_id.

Revision ID: 0009
Revises: 0008
"""
import sqlalchemy as sa
from alembic import op

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None

NEW_CATEGORY = "category in ('announcement','update','subscription','alert','offer')"
OLD_CATEGORY = "category in ('announcement','update','subscription','alert')"
NOTE_COLUMNS = "id, dairy_id, category, title_en, title_mr, body_en, body_mr, is_sample, created_at"


def _rebuild_notifications_sqlite(new: bool) -> None:
    extra = """, audience VARCHAR(20) NOT NULL DEFAULT 'all', audience_label VARCHAR(160) NOT NULL DEFAULT '',
        scheduled_at DATETIME, seq INTEGER, recipient_count INTEGER NOT NULL DEFAULT 0, created_by INTEGER,
        FOREIGN KEY(created_by) REFERENCES staff_users (id)""" if new else ""
    op.execute("PRAGMA foreign_keys=OFF")
    op.execute(f"""CREATE TABLE notifications_new (
        id INTEGER NOT NULL, dairy_id INTEGER, category VARCHAR(20) NOT NULL, title_en VARCHAR(160) NOT NULL,
        title_mr VARCHAR(160) NOT NULL, body_en TEXT NOT NULL, body_mr TEXT NOT NULL, is_sample BOOLEAN NOT NULL,
        created_at DATETIME NOT NULL{extra},
        CONSTRAINT ck_notification_category CHECK ({NEW_CATEGORY if new else OLD_CATEGORY}),
        FOREIGN KEY(dairy_id) REFERENCES dairies (id), PRIMARY KEY (id))""")
    if new:
        op.execute(f"INSERT INTO notifications_new ({NOTE_COLUMNS}, seq) SELECT {NOTE_COLUMNS}, id FROM notifications")
    else:
        op.execute(f"""INSERT INTO notifications_new ({NOTE_COLUMNS}) SELECT id, dairy_id,
            CASE WHEN category = 'offer' THEN 'announcement' ELSE category END, title_en, title_mr, body_en, body_mr, is_sample,
            created_at FROM notifications""")
    op.execute("DROP TABLE notifications")
    op.execute("ALTER TABLE notifications_new RENAME TO notifications")
    op.execute("CREATE INDEX ix_notifications_dairy_id ON notifications (dairy_id)")
    if new:
        op.execute("CREATE UNIQUE INDEX uq_notifications_seq ON notifications (seq)")
    op.execute("PRAGMA foreign_keys=ON")


def upgrade() -> None:
    op.add_column('ads', sa.Column('audience', sa.String(length=20), server_default='all', nullable=False))
    op.add_column('ads', sa.Column('audience_values', sa.Text(), server_default='[]', nullable=False))
    op.add_column('ads', sa.Column('image_id', sa.String(length=36), nullable=True))
    op.add_column('ads', sa.Column('created_by', sa.Integer(), nullable=True))

    if op.get_bind().dialect.name == "sqlite":
        _rebuild_notifications_sqlite(new=True)
    else:
        op.drop_constraint('ck_notification_category', 'notifications', type_='check')
        op.create_check_constraint('ck_notification_category', 'notifications', NEW_CATEGORY)
        op.add_column('notifications', sa.Column('audience', sa.String(length=20), server_default='all', nullable=False))
        op.add_column('notifications', sa.Column('audience_label', sa.String(length=160), server_default='', nullable=False))
        op.add_column('notifications', sa.Column('scheduled_at', sa.DateTime(), nullable=True))
        op.add_column('notifications', sa.Column('seq', sa.Integer(), nullable=True))
        op.add_column('notifications', sa.Column('recipient_count', sa.Integer(), server_default='0', nullable=False))
        op.add_column('notifications', sa.Column('created_by', sa.Integer(), sa.ForeignKey('staff_users.id'), nullable=True))
        op.execute("UPDATE notifications SET seq = id")
        op.create_index('uq_notifications_seq', 'notifications', ['seq'], unique=True)

    op.create_table('notification_targets',
        sa.Column('notification_id', sa.Integer(), nullable=False),
        sa.Column('dairy_id', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['notification_id'], ['notifications.id']),
        sa.ForeignKeyConstraint(['dairy_id'], ['dairies.id']),
        sa.PrimaryKeyConstraint('notification_id', 'dairy_id'),
    )
    op.create_index('ix_notification_targets_dairy_id', 'notification_targets', ['dairy_id'])
    op.create_table('media',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('content_type', sa.String(length=30), nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=False),
        sa.Column('size', sa.Integer(), nullable=False),
        sa.Column('created_by', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['created_by'], ['staff_users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.add_column('users', sa.Column('last_seen_at', sa.DateTime(), nullable=True))
    with op.batch_alter_table('subscriptions') as b:
        b.add_column(sa.Column('next_plan_id', sa.Integer(), sa.ForeignKey('plans.id', name='fk_subscriptions_next_plan'), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('subscriptions') as b:
        b.drop_column('next_plan_id')
    op.drop_column('users', 'last_seen_at')
    op.drop_table('media')
    op.drop_index('ix_notification_targets_dairy_id', table_name='notification_targets')
    op.drop_table('notification_targets')
    if op.get_bind().dialect.name == "sqlite":
        _rebuild_notifications_sqlite(new=False)
    else:
        op.drop_index('uq_notifications_seq', table_name='notifications')
        for c in ('created_by', 'recipient_count', 'seq', 'scheduled_at', 'audience_label', 'audience'):
            op.drop_column('notifications', c)
        op.execute("UPDATE notifications SET category = 'announcement' WHERE category = 'offer'")
        op.drop_constraint('ck_notification_category', 'notifications', type_='check')
        op.create_check_constraint('ck_notification_category', 'notifications', OLD_CATEGORY)
    for c in ('created_by', 'image_id', 'audience_values', 'audience'):
        op.drop_column('ads', c)
