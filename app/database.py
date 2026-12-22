"""Database connections: the service's own schema in PostgreSQL (read-write) and Glixify MySQL (read-only)."""
from functools import lru_cache

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings


def make_service_engine(url: str, schema: str) -> Engine:
    """Engine for the service's tables. Every connection's search_path is set to the service
    schema alone, so unqualified table names resolve only there and never to "public" or any
    other schema of a shared database. If the schema does not exist, queries fail instead of
    falling back elsewhere. Used by the application, the workers and Alembic."""
    return create_engine(url, pool_pre_ping=True, connect_args={"options": f"-c search_path={schema}"})


@lru_cache
def service_engine() -> Engine:
    settings = get_settings()
    return make_service_engine(settings.database_url, settings.database_schema)


@lru_cache
def session_factory() -> sessionmaker[Session]:
    return sessionmaker(service_engine(), expire_on_commit=False)


def make_glixify_engine(url: str) -> Engine:
    """Engine for Glixify MySQL. Every connection is put in read-only mode as a second
    safeguard; the primary safeguard is a database user with SELECT-only grants."""
    engine = create_engine(url, pool_pre_ping=True, pool_recycle=1800)

    @event.listens_for(engine, "connect")
    def _read_only(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("SET SESSION TRANSACTION READ ONLY")
        cursor.close()

    return engine


@lru_cache
def glixify_engine() -> Engine:
    return make_glixify_engine(get_settings().glixify_mysql_url)
