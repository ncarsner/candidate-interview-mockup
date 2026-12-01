"""PostgreSQL access: a small psycopg2 pool and a transaction context manager.

Rule: always use %s placeholders with a parameter tuple. Never build SQL with f-strings or concatenation.
"""

from contextlib import contextmanager
from pathlib import Path

import psycopg2
import psycopg2.extras
import psycopg2.pool
from flask import current_app

_pool: psycopg2.pool.ThreadedConnectionPool | None = None


def init_pool(app) -> psycopg2.pool.ThreadedConnectionPool:
    global _pool
    if _pool is not None:
        _pool.closeall()
    _pool = psycopg2.pool.ThreadedConnectionPool(1, app.config["DB_POOL_MAX"], dsn=app.config["DATABASE_URL"])
    return _pool


@contextmanager
def get_db():
    """Yield a connection; commit on success, roll back on error, always return it."""
    pool = _pool if _pool is not None else init_pool(current_app)
    conn = pool.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn)


@contextmanager
def cursor():
    """Convenience: a dict cursor inside a transaction."""
    with get_db() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        yield cur


def init_schema():
    sql = (Path(__file__).resolve().parent.parent / "schema.sql").read_text()
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(sql)


def audit(cur, actor, event, attempt_id=None, detail=None):
    cur.execute(
        "INSERT INTO audit_events (attempt_id, actor, event, detail) VALUES (%s, %s, %s, %s)",
        (attempt_id, actor, event, psycopg2.extras.Json(detail or {})),
    )
