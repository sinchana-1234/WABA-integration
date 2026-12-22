"""Alembic environment: migrates only the service's own schema (DATABASE_SCHEMA, default
whatsapp_notify), which may sit inside a database shared with other applications.

Isolation from the other tables of that database:
- every connection's search_path is the service schema alone (app.database.make_service_engine);
- migrations refuse to run if that schema does not exist; they never create it (the database
  administrator does, once, with approval);
- the migration history (alembic_version) is kept inside the service schema, separate from any
  other application's alembic_version;
- autogenerate only considers this service's own tables, so it can never propose changes to,
  or drops of, tables it does not own.
"""
import os

from alembic import context
from sqlalchemy import text

from app.config import validate_schema_name
from app.database import make_service_engine
from app.models import Base

target_metadata = Base.metadata


def _settings():
    from app.config import get_settings
    return get_settings()


def _url() -> str:
    # DATABASE_URL from the environment (or .env through app settings).
    return os.environ.get("DATABASE_URL") or _settings().database_url


def _schema() -> str:
    value = os.environ.get("DATABASE_SCHEMA")
    return validate_schema_name(value) if value else _settings().database_schema


def _include_name(name, type_, parent_names) -> bool:
    """Autogenerate compares only the service's own tables; anything else is invisible to it."""
    if type_ == "table":
        return name in target_metadata.tables
    return True


def _configure(schema: str, **kwargs) -> None:
    context.configure(target_metadata=target_metadata, version_table_schema=schema,
                      include_name=_include_name, **kwargs)


def run_migrations_offline() -> None:
    # `alembic upgrade head --sql` prints the SQL for review (for example by the DBA).
    schema = _schema()
    _configure(schema, url=_url(), literal_binds=True)
    with context.begin_transaction():
        context.execute(f"SET search_path TO {schema}")
        context.run_migrations()


def run_migrations_online() -> None:
    schema = _schema()
    engine = make_service_engine(_url(), schema)
    try:
        # Checked on its own connection so the migration below runs in Alembic's own transaction.
        with engine.connect() as check:
            current = check.execute(text("SELECT current_schema()")).scalar()
        if current != schema:
            raise SystemExit(
                f"Schema '{schema}' does not exist in this database. Migrations never create it: "
                "the database administrator creates it once (see README), then run this again.")
        with engine.connect() as connection:
            _configure(schema, connection=connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
