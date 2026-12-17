"""Schema & deterministic seed initializer for VoltFleet Supabase PostgreSQL."""

from __future__ import annotations

import argparse
from pathlib import Path

from werkzeug.security import generate_password_hash

from core.database import clear_pool, get_connection, validate_schema_name

CORE_DIR = Path(__file__).resolve().parent
SCHEMA_SQL_PATH = CORE_DIR / "schema_postgres.sql"
SEED_SQL_PATH = CORE_DIR / "seed_data.sql"

SEED_STAFF_USERS = [
    ("STF-000", "System Administrator", "admin@voltfleet.my", "Admin@123", "Admin", None),
    ("STF-001", "Lim Wei Jun", "lim.weijun@voltfleet.my", "VoltFleet@123", "Procurement_Officer", None),
    ("STF-002", "Low Wei Kean", "low.weikean@voltfleet.my", "VoltFleet@123", "Workshop_Manager", None),
    ("STF-003", "Wong Li Hang", "wong.lihang@voltfleet.my", "VoltFleet@123", "Billing_Officer", None),
    ("STF-004", "Ir. Ahmad Faiz bin Razak", "faiz.razak@voltfleet.my", "VoltFleet@123", "Technician", "TECH-001"),
]


def init_database(schema: str = "public", *, reset: bool = False) -> None:
    """Create schema (if non-public), apply 16-table DDL, and load deterministic seed data."""
    safe_schema = validate_schema_name(schema)
    schema_sql = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    seed_sql = SEED_SQL_PATH.read_text(encoding="utf-8")

    # Refuse to overwrite an already-populated schema unless --reset is passed
    if not reset:
        with get_connection(autocommit=True) as check_conn:
            existing = check_conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM information_schema.tables
                WHERE table_schema = %s AND table_type = 'BASE TABLE'
                """,
                (safe_schema,),
            ).fetchone()
            if existing and existing["cnt"] > 0:
                raise RuntimeError(
                    f"Refusing to overwrite existing tables in schema '{safe_schema}' without --reset."
                )

    # Create target schema if not public
    if safe_schema != "public":
        with get_connection(autocommit=True) as admin_conn:
            if reset:
                admin_conn.execute(f"DROP SCHEMA IF EXISTS {safe_schema} CASCADE")
            admin_conn.execute(f"CREATE SCHEMA IF NOT EXISTS {safe_schema}")

    with get_connection(schema=safe_schema) as conn:
        with conn.transaction():
            conn.execute(schema_sql)
            conn.execute(seed_sql)
            for staff_id, full_name, email, raw_pw, role, tech_id in SEED_STAFF_USERS:
                pw_hash = generate_password_hash(raw_pw)
                conn.execute(
                    """
                    INSERT INTO staff_user (
                        staff_id, full_name, email, password_hash, role, technician_id, account_status
                    ) VALUES (%s, %s, %s, %s, %s, %s, 'Active')
                    """,
                    (staff_id, full_name, email, pw_hash, role, tech_id),
                )
    clear_pool(safe_schema)


def drop_schema(schema: str) -> None:
    """Drop an isolated test schema (refuses to drop public)."""
    safe_schema = validate_schema_name(schema)
    if safe_schema == "public":
        raise RuntimeError("Refusing to drop public schema!")
    clear_pool(safe_schema)
    with get_connection(autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {safe_schema} CASCADE")


def main() -> None:
    parser = argparse.ArgumentParser(description="Initialize VoltFleet 16-table PostgreSQL database.")
    parser.add_argument("--reset", action="store_true", help="Drop and recreate tables/seed data.")
    parser.add_argument("--schema", default="public", help="Target PostgreSQL schema (default: public).")
    args = parser.parse_args()

    init_database(schema=args.schema, reset=args.reset)
    print(f"[OK] VoltFleet 16-table schema & deterministic seed initialized in schema '{args.schema}'.")


if __name__ == "__main__":
    main()
