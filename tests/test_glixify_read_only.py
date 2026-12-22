"""Glixify MySQL is only ever read."""
import ast
import inspect
import re

from app.database import make_glixify_engine
from app.integrations import glixify_directory

WRITE_WORDS = re.compile(r"\b(INSERT|UPDATE|DELETE|REPLACE|MERGE|ALTER|DROP|CREATE|TRUNCATE|GRANT|CALL)\b")


def _sql_strings():
    tree = ast.parse(inspect.getsource(glixify_directory))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "text":
            yield " ".join(n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str))


def test_every_glixify_query_is_a_select():
    statements = list(_sql_strings())
    assert len(statements) == 5
    for sql in statements:
        assert sql.lstrip().upper().startswith("SELECT"), sql
        assert not WRITE_WORDS.search(sql.upper()), sql
    assert "consent_master" in " ".join(statements)
    assert glixify_directory._CURRENT.upper().count("SELECT") == 0


def test_every_glixify_connection_is_switched_to_read_only():
    executed = []

    class Cursor:
        def execute(self, sql):
            executed.append(sql)

        def close(self):
            pass

    class Connection:
        def cursor(self):
            return Cursor()

    engine = make_glixify_engine("mysql+pymysql://user:pass@localhost/db")  # no connection is opened here
    hooks = [fn for fn in engine.pool.dispatch.connect if fn.__name__ == "_read_only"]
    assert len(hooks) == 1                       # runs for every new pooled connection
    hooks[0](Connection(), None)
    assert executed == ["SET SESSION TRANSACTION READ ONLY"]
