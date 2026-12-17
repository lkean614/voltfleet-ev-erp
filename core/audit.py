"""NFR-2 Immutable Audit Log Writer."""

from __future__ import annotations

from typing import Any
import psycopg


def log_audit(
    conn: psycopg.Connection,
    *,
    staff_id: str,
    module_code: str,
    action_type: str,
    entity_type: str,
    entity_id: str,
    old_value: Any = None,
    new_value: Any = None,
    remarks: str | None = None,
) -> None:
    """Insert an immutable NFR-2 audit_log entry within the caller's transaction."""
    conn.execute(
        """
        INSERT INTO audit_log (
            staff_id, module_code, action_type, entity_type, entity_id,
            old_value, new_value, remarks
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            staff_id,
            module_code,
            action_type,
            entity_type,
            entity_id,
            None if old_value is None else str(old_value),
            None if new_value is None else str(new_value),
            None if remarks is None else str(remarks)[:255],
        ),
    )
