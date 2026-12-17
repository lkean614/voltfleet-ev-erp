"""Tier 3: Supabase PostgreSQL connection, .env discovery, schema & transaction helpers."""

from __future__ import annotations

import atexit
from datetime import date, datetime
import os
from queue import Empty, Full, LifoQueue
import re
import secrets
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv
from psycopg import pq, sql
from psycopg.rows import dict_row

_SCHEMA_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_ENV_LOADED = False
_EPHEMERAL_SECRET_KEY = secrets.token_hex(32)
_PLACEHOLDER_SECRET_KEY = "change-me-to-a-random-secret"
MYT = ZoneInfo("Asia/Kuala_Lumpur")

_POOL_LOCK = threading.Lock()
_POOLS: dict[str, LifoQueue[psycopg.Connection]] = {}


def now_myt() -> datetime:
    """Return current naive wall-clock datetime in Asia/Kuala_Lumpur (MYT)."""
    return datetime.now(MYT).replace(tzinfo=None)


def today_myt() -> date:
    """Return current calendar date in Asia/Kuala_Lumpur (MYT)."""
    return datetime.now(MYT).date()


def discover_env_file() -> Path | None:
    """Locate .env in cwd, repo root, or git common-dir parent (for worktrees)."""
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent.parent / ".env",
    ]
    for path in candidates:
        if path.is_file():
            return path

    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        common_dir = Path(res.stdout.strip())
        if not common_dir.is_absolute():
            common_dir = (Path(__file__).resolve().parent.parent / common_dir).resolve()
        parent_env = common_dir.parent / ".env"
        if parent_env.is_file():
            return parent_env
    except Exception:
        pass
    return None


def ensure_env_loaded() -> None:
    """Load .env once if DATABASE_URL is not already set."""
    global _ENV_LOADED
    if _ENV_LOADED and os.environ.get("DATABASE_URL"):
        return
    env_path = discover_env_file()
    if env_path is not None:
        load_dotenv(env_path, override=False)
    _ENV_LOADED = True


def validate_schema_name(schema: str) -> str:
    """Validate PostgreSQL schema identifier to prevent SQL injection."""
    if not _SCHEMA_RE.match(schema):
        raise ValueError(f"Invalid PostgreSQL schema name: {schema!r}")
    return schema


def get_database_url() -> str:
    ensure_env_loaded()
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured in environment or .env")
    return url


def get_secret_key(*, allow_ephemeral: bool = False) -> str:
    ensure_env_loaded()
    key = (os.environ.get("FLASK_SECRET_KEY") or "").strip()
    if key and key != _PLACEHOLDER_SECRET_KEY and len(key) >= 32:
        return key
    if allow_ephemeral or os.environ.get("FLASK_DEBUG") == "1":
        return _EPHEMERAL_SECRET_KEY
    raise RuntimeError(
        "FLASK_SECRET_KEY must be set to a random secret (>= 32 chars) and not the example placeholder."
    )


def get_connection(schema: str | None = None, *, autocommit: bool = False) -> psycopg.Connection:
    """Open a psycopg v3 connection with dict_row, MYT timezone, and optional search_path."""
    url = get_database_url()
    conn = psycopg.connect(url, row_factory=dict_row, autocommit=autocommit)
    conn.execute("SET TIME ZONE 'Asia/Kuala_Lumpur'")
    if schema:
        safe_schema = validate_schema_name(schema)
        conn.execute(f"SET search_path TO {safe_schema}")
    if not autocommit:
        conn.commit()
    return conn


def _get_pool(schema_key: str) -> LifoQueue[psycopg.Connection]:
    with _POOL_LOCK:
        pool = _POOLS.get(schema_key)
        if pool is None:
            pool = LifoQueue(maxsize=10)
            _POOLS[schema_key] = pool
        return pool


def acquire_pooled_connection(schema: str | None = None) -> psycopg.Connection:
    """Borrow a healthy connection from the per-schema pool or open a new one."""
    schema_key = validate_schema_name(schema) if schema else "public"
    pool = _get_pool(schema_key)
    while True:
        try:
            conn = pool.get_nowait()
        except Empty:
            break
        if conn.closed or conn.broken:
            try:
                conn.close()
            except Exception:
                pass
            continue
        return conn
    return get_connection(schema=schema)


def release_pooled_connection(conn: psycopg.Connection | None, schema: str | None = None) -> None:
    """Return a clean idle connection to the per-schema pool, or close if unusable/full."""
    if conn is None:
        return
    if conn.closed or conn.broken:
        try:
            conn.close()
        except Exception:
            pass
        return
    try:
        if conn.info.transaction_status != pq.TransactionStatus.IDLE:
            conn.rollback()
        schema_key = validate_schema_name(schema) if schema else "public"
        _get_pool(schema_key).put_nowait(conn)
    except (Full, Exception):
        try:
            conn.close()
        except Exception:
            pass


def clear_pool(schema: str | None = None) -> None:
    """Close and drain pooled connections for one schema or all schemas."""
    with _POOL_LOCK:
        keys = [validate_schema_name(schema)] if schema else list(_POOLS.keys())
        pools = [_POOLS.pop(k, None) for k in keys]
    for pool in pools:
        if pool is None:
            continue
        while True:
            try:
                conn = pool.get_nowait()
            except Empty:
                break
            try:
                if not conn.closed:
                    conn.close()
            except Exception:
                pass


atexit.register(clear_pool)


@contextmanager
def db_connection(
    app_config: dict | None = None,
    *,
    conn: psycopg.Connection | None = None,
) -> Iterator[psycopg.Connection]:
    """Yield caller's conn, TEST_CONN if injected, or a request-scoped pooled connection on flask.g."""
    if conn is not None:
        yield conn
        return

    test_conn = app_config.get("TEST_CONN") if app_config else None
    if test_conn is not None:
        yield test_conn
        return

    schema = app_config.get("DB_SCHEMA") if app_config else None
    from flask import g, has_app_context

    if has_app_context():
        req_conn = getattr(g, "_request_db_conn", None)
        if req_conn is None or req_conn.closed:
            req_conn = acquire_pooled_connection(schema=schema)
            g._request_db_conn = req_conn
            g._request_db_schema = schema
            g._db_conn_depth = 0
        g._db_conn_depth += 1
        try:
            yield req_conn
            if g._db_conn_depth == 1:
                req_conn.commit()
        except Exception:
            req_conn.rollback()
            raise
        finally:
            g._db_conn_depth -= 1
        return

    opened_conn = acquire_pooled_connection(schema=schema)
    try:
        yield opened_conn
        opened_conn.commit()
    except Exception:
        opened_conn.rollback()
        raise
    finally:
        release_pooled_connection(opened_conn, schema=schema)


def next_prefixed_id(
    conn: psycopg.Connection,
    table: str,
    id_col: str,
    prefix: str,
    width: int = 3,
    *,
    start_num: int = 0,
) -> str:
    """Generate next sequential prefixed ID safely using a schema-scoped transaction advisory lock."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema() || ':' || %s))", (f"{table}:{prefix}",))
    regex = rf"^{re.escape(prefix)}([0-9]+)$"
    query = sql.SQL(
        "SELECT MAX(CAST(SUBSTRING({col} FROM %s) AS BIGINT)) AS max_num "
        "FROM {tbl} WHERE {col} ~ %s"
    ).format(
        col=sql.Identifier(id_col),
        tbl=sql.Identifier(table),
    )
    row = conn.execute(query, (regex, regex)).fetchone()
    max_num = max(start_num, int(row["max_num"]) if row and row["max_num"] is not None else 0)
    return f"{prefix}{max_num + 1:0{width}d}"
