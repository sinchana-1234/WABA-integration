"""The guard that keeps automated tests away from any database that is not explicitly disposable."""
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from tests import conftest


def _fresh(monkeypatch, url):
    monkeypatch.setattr(conftest, "_checked", {})
    monkeypatch.setenv("GUARD_CHECK_URL", url)
    return conftest.require_test_database


def test_unmarked_database_is_refused(monkeypatch):
    url = conftest.require_test_database("TEST_DATABASE_URL")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(f"COMMENT ON DATABASE {make_url(url).database} IS NULL"))
    try:
        with pytest.raises(pytest.fail.Exception, match="not marked disposable"):
            _fresh(monkeypatch, url)("GUARD_CHECK_URL")
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"COMMENT ON DATABASE {make_url(url).database} IS '{conftest.TEST_DB_MARKER}'"))
        engine.dispose()


def test_database_with_other_tables_is_refused(monkeypatch, sessions, engine):
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id int)"))   # looks like someone else's data
    try:
        with pytest.raises(pytest.fail.Exception, match="contains other tables"):
            _fresh(monkeypatch, str(engine.url.render_as_string(hide_password=False)))("GUARD_CHECK_URL")
    finally:
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE users"))


def test_name_without_test_is_refused(monkeypatch):
    with pytest.raises(pytest.fail.Exception, match="must contain 'test'"):
        _fresh(monkeypatch, "postgresql+psycopg://u:p@localhost/glixify_whatsapp")("GUARD_CHECK_URL")


def test_missing_url_is_refused(monkeypatch):
    monkeypatch.setattr(conftest, "_checked", {})
    monkeypatch.delenv("GUARD_CHECK_URL", raising=False)
    with pytest.raises(pytest.fail.Exception, match="Set GUARD_CHECK_URL"):
        conftest.require_test_database("GUARD_CHECK_URL")
