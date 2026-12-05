"""feed types and units: cow and buffalo feed merged into one 'feed' type (types are now feed / mineral),
and feed can also be sold by the litre or as a ready pack (units: bag, kg, litre, pack)

Revision ID: 0006
Revises: 0005
"""
from alembic import op


revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None

NEW_CATEGORY = "category in ('feed','mineral')"
NEW_UNIT = "unit in ('bag','kg','litre','pack')"
OLD_CATEGORY = "category in ('cow','buffalo','mineral')"
OLD_UNIT = "unit in ('bag','kg')"


def _rebuild(category_check: str, unit_check: str, category_sql: str, unit_sql: str) -> None:
    if op.get_bind().dialect.name == "sqlite":
        # SQLite cannot alter a CHECK: build the new table beside the old one, copy, swap.
        op.execute("PRAGMA foreign_keys=OFF")
        op.execute(f"""CREATE TABLE feed_products_new (
            id VARCHAR(36) NOT NULL, dairy_id INTEGER NOT NULL, name VARCHAR(120) NOT NULL, category VARCHAR(10) NOT NULL,
            unit VARCHAR(10) NOT NULL, price_paise BIGINT NOT NULL, active BOOLEAN NOT NULL, created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL, rev BIGINT NOT NULL,
            CONSTRAINT ck_feed_product_category CHECK ({category_check}),
            CONSTRAINT ck_feed_product_unit CHECK ({unit_check}),
            CONSTRAINT ck_feed_product_price CHECK (price_paise >= 0),
            PRIMARY KEY (id), FOREIGN KEY(dairy_id) REFERENCES dairies (id))""")
        op.execute(f"""INSERT INTO feed_products_new SELECT id, dairy_id, name, {category_sql}, {unit_sql}, price_paise, active,
            created_at, updated_at, rev FROM feed_products""")
        op.execute("DROP TABLE feed_products")
        op.execute("ALTER TABLE feed_products_new RENAME TO feed_products")
        op.execute("CREATE INDEX ix_feed_products_dairy_rev ON feed_products (dairy_id, rev)")
        op.execute("PRAGMA foreign_keys=ON")
    else:
        op.drop_constraint("ck_feed_product_category", "feed_products", type_="check")
        op.drop_constraint("ck_feed_product_unit", "feed_products", type_="check")
        op.execute(f"UPDATE feed_products SET category = {category_sql}, unit = {unit_sql}")
        op.create_check_constraint("ck_feed_product_category", "feed_products", category_check)
        op.create_check_constraint("ck_feed_product_unit", "feed_products", unit_check)
    op.execute(f"UPDATE feed_issues SET category = {category_sql}, unit = {unit_sql}")


def upgrade() -> None:
    _rebuild(NEW_CATEGORY, NEW_UNIT, "CASE WHEN category IN ('cow','buffalo') THEN 'feed' ELSE category END", "unit")


def downgrade() -> None:
    # litre / pack have no older equivalent: kept as bag so the old constraint holds
    _rebuild(OLD_CATEGORY, OLD_UNIT, "CASE WHEN category = 'feed' THEN 'cow' ELSE category END",
             "CASE WHEN unit IN ('litre','pack') THEN 'bag' ELSE unit END")
