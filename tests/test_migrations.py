"""The Alembic migration creates exactly the tables the models describe, inside the service schema
only, and can be reversed. Other applications' tables in the same database are never touched."""
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

from app.database import make_service_engine
from app.models import Base
from tests.conftest import TEST_SCHEMA, require_test_database


@pytest.fixture
def migration_db(monkeypatch):
    """The migration test database with an empty service schema."""
    url = require_test_database("TEST_MIGRATION_DATABASE_URL")
    assert url != require_test_database("TEST_DATABASE_URL"), "use a separate database for migrations"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("DATABASE_SCHEMA", TEST_SCHEMA)
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {TEST_SCHEMA} CASCADE"))
        conn.execute(text(f"CREATE SCHEMA {TEST_SCHEMA}"))
    yield url, admin
    admin.dispose()


def test_upgrade_matches_models_and_downgrade_is_clean(migration_db):
    url, _ = migration_db
    engine = make_service_engine(url, TEST_SCHEMA)
    config = Config("alembic.ini")

    command.upgrade(config, "head")
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []

    command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names(schema=TEST_SCHEMA)) == {"alembic_version"}
    engine.dispose()


def test_shared_database_tables_are_never_touched(migration_db):
    """Simulates the shared Glixify database: it already has its own tables and its own
    alembic_version in "public", plus an unrelated table inside our schema."""
    url, admin = migration_db
    with admin.begin() as conn:
        conn.execute(text("CREATE TABLE public.alembic_version (version_num varchar(32) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO public.alembic_version VALUES ('glixify_rev_abc')"))
        conn.execute(text("CREATE TABLE public.glucose_readings (id int)"))
        conn.execute(text("INSERT INTO public.glucose_readings VALUES (1), (2)"))
        conn.execute(text(f"CREATE TABLE {TEST_SCHEMA}.unrelated_table (id int)"))
    config = Config("alembic.ini")
    try:
        command.upgrade(config, "head")
        # Future autogenerate sees nothing to change: it never proposes dropping tables it does not own.
        command.check(config)
        command.downgrade(config, "base")
        with admin.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM public.alembic_version")).scalar() == "glixify_rev_abc"
            assert conn.execute(text("SELECT count(*) FROM public.glucose_readings")).scalar() == 2
        tables = set(inspect(admin).get_table_names(schema=TEST_SCHEMA))
        assert tables == {"alembic_version", "unrelated_table"}
    finally:
        with admin.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS public.alembic_version, public.glucose_readings"))
            conn.execute(text(f"DROP TABLE IF EXISTS {TEST_SCHEMA}.unrelated_table"))


def test_migration_refuses_when_schema_is_missing(migration_db):
    _, admin = migration_db
    with admin.begin() as conn:
        conn.execute(text(f"DROP SCHEMA {TEST_SCHEMA} CASCADE"))
    with pytest.raises(SystemExit, match="does not exist"):
        command.upgrade(Config("alembic.ini"), "head")
    # Nothing was created anywhere else (for example in "public").
    assert inspect(admin).get_table_names(schema="public") == []
