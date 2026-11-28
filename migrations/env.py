"""Alembic environment. Run `alembic revision --autogenerate -m "..."` for every future schema change."""
import sys
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mydairy.schema import Base  # noqa: E402

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if not url:
        from mydairy.config import load_settings
        url = load_settings().database_url
    return url


def run_migrations_online() -> None:
    engine = create_engine(_url())
    with engine.connect() as connection:
        # render_as_batch lets SQLite alter tables safely; it is a no-op on PostgreSQL.
        context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations_online()
