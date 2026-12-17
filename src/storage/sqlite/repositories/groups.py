"""SQLite repository for lightweight account_groups and account_group_members."""
from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Optional
import uuid

from ..connection import SqliteConnectionManager, utc_now_iso
from ..migrations import bump_write_seq
from .accounts import record_audit_log_in_tx


_UNSET = object()


def _normalize_member_ids(account_ids: Iterable[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in account_ids:
        cleaned = str(raw or "").strip()
        if not cleaned:
            raise ValueError("group member account_id must be non-empty")
        if cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def _validate_active_accounts_in_tx(conn: sqlite3.Connection, account_ids: list[str]) -> None:
    if not account_ids:
        return
    placeholders = ",".join("?" for _ in account_ids)
    rows = conn.execute(
        f"SELECT account_id, status FROM accounts WHERE account_id IN ({placeholders})",
        account_ids,
    ).fetchall()
    status_by_id = {str(row["account_id"]): str(row["status"]) for row in rows}
    missing = [acc for acc in account_ids if acc not in status_by_id]
    if missing:
        raise ValueError(f"group member account(s) not found: {missing}")
    archived = [acc for acc in account_ids if status_by_id[acc] == "archived"]
    if archived:
        raise ValueError(f"archived account(s) cannot be added to a group: {archived}")


def _load_group_in_conn(conn: sqlite3.Connection, group_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM account_groups WHERE group_id = ?",
        (group_id,),
    ).fetchone()
    if row is None:
        return None
    members = conn.execute(
        """
        SELECT account_id FROM account_group_members
        WHERE group_id = ?
        ORDER BY added_at_utc ASC, rowid ASC
        """,
        (group_id,),
    ).fetchall()
    return {
        "group_id": str(row["group_id"]),
        "name": str(row["name"]),
        "description": row["description"],
        "display_order": int(row["display_order"]),
        "archived": bool(row["archived"]),
        "account_ids": [str(member["account_id"]) for member in members],
        "created_at_utc": str(row["created_at_utc"]),
        "updated_at_utc": str(row["updated_at_utc"]),
    }


class SqliteGroupsRepository:
    """Pure relation-mapping repository for ``account_groups``."""

    def __init__(self, conn_manager: SqliteConnectionManager) -> None:
        self._conn_manager = conn_manager

    def get_group(self, group_id: str) -> Optional[dict[str, Any]]:
        cleaned = str(group_id or "").strip()
        if not cleaned:
            raise ValueError("group_id is required")
        with self._conn_manager.read_connection() as conn:
            return _load_group_in_conn(conn, cleaned)

    def list_groups(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT group_id FROM account_groups"
        if not include_archived:
            sql += " WHERE archived = 0"
        sql += " ORDER BY display_order ASC, group_id ASC"
        with self._conn_manager.read_connection() as conn:
            rows = conn.execute(sql).fetchall()
            result = []
            for row in rows:
                loaded = _load_group_in_conn(conn, str(row["group_id"]))
                if loaded is not None:
                    result.append(loaded)
        return result

    def create_group(
        self,
        *,
        name: str,
        group_id: Optional[str] = None,
        description: Optional[str] = None,
        display_order: int = 0,
        account_ids: Iterable[str] = (),
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned_name = str(name or "").strip()
        if not cleaned_name:
            raise ValueError("group name is required")
        resolved_id = (
            str(group_id).strip()
            if group_id is not None
            else f"grp_{uuid.uuid4().hex[:12]}"
        )
        if not resolved_id or len(resolved_id) > 64:
            raise ValueError(f"invalid group_id: {group_id!r}")
        members = _normalize_member_ids(account_ids)

        with self._conn_manager.write_transaction() as conn:
            _validate_active_accounts_in_tx(conn, members)
            now_utc = utc_now_iso()
            conn.execute(
                """
                INSERT INTO account_groups(
                    group_id, name, description, display_order, archived,
                    created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (resolved_id, cleaned_name, description, int(display_order), now_utc, now_utc),
            )
            for account_id in members:
                conn.execute(
                    """
                    INSERT INTO account_group_members(group_id, account_id, added_at_utc)
                    VALUES (?, ?, ?)
                    """,
                    (resolved_id, account_id, now_utc),
                )
            created = _load_group_in_conn(conn, resolved_id)
            assert created is not None
            record_audit_log_in_tx(
                conn,
                entity_type="account_group",
                record_id=resolved_id,
                account=None,
                action="create",
                actor=actor,
                before=None,
                after=created,
                reason=reason,
                created_at_utc=now_utc,
            )
            bump_write_seq(conn)
            return created

    def update_group(
        self,
        group_id: str,
        *,
        name: Any = _UNSET,
        description: Any = _UNSET,
        display_order: Any = _UNSET,
        archived: Any = _UNSET,
        account_ids: Any = _UNSET,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned_id = str(group_id or "").strip()
        if not cleaned_id:
            raise ValueError("group_id is required")
        updates: dict[str, Any] = {}
        if name is not _UNSET:
            cleaned_name = str(name or "").strip()
            if not cleaned_name:
                raise ValueError("group name must be non-empty")
            updates["name"] = cleaned_name
        if description is not _UNSET:
            updates["description"] = description
        if display_order is not _UNSET:
            updates["display_order"] = int(display_order)
        if archived is not _UNSET:
            updates["archived"] = 1 if bool(archived) else 0
        normalized_members = (
            _normalize_member_ids(account_ids)
            if account_ids is not _UNSET
            else None
        )

        with self._conn_manager.write_transaction() as conn:
            before = _load_group_in_conn(conn, cleaned_id)
            if before is None:
                raise KeyError(f"account group not found: {cleaned_id}")
            if not updates and normalized_members is None:
                return before
            now_utc = utc_now_iso()
            if normalized_members is not None:
                _validate_active_accounts_in_tx(conn, normalized_members)
                conn.execute(
                    "DELETE FROM account_group_members WHERE group_id = ?",
                    (cleaned_id,),
                )
                for account_id in normalized_members:
                    conn.execute(
                        """
                        INSERT INTO account_group_members(group_id, account_id, added_at_utc)
                        VALUES (?, ?, ?)
                        """,
                        (cleaned_id, account_id, now_utc),
                    )
            updates["updated_at_utc"] = now_utc
            set_clause = ", ".join(f"{col} = ?" for col in updates)
            conn.execute(
                f"UPDATE account_groups SET {set_clause} WHERE group_id = ?",
                [*updates.values(), cleaned_id],
            )
            after = _load_group_in_conn(conn, cleaned_id)
            assert after is not None
            record_audit_log_in_tx(
                conn,
                entity_type="account_group",
                record_id=cleaned_id,
                account=None,
                action="update",
                actor=actor,
                before=before,
                after=after,
                reason=reason,
                created_at_utc=now_utc,
            )
            bump_write_seq(conn)
            return after

    def delete_group(
        self,
        group_id: str,
        *,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> bool:
        """Delete only the group mapping; never deletes underlying accounts or holdings."""
        cleaned_id = str(group_id or "").strip()
        if not cleaned_id:
            raise ValueError("group_id is required")
        with self._conn_manager.write_transaction() as conn:
            before = _load_group_in_conn(conn, cleaned_id)
            if before is None:
                return False
            conn.execute("DELETE FROM account_groups WHERE group_id = ?", (cleaned_id,))
            now_utc = utc_now_iso()
            record_audit_log_in_tx(
                conn,
                entity_type="account_group",
                record_id=cleaned_id,
                account=None,
                action="delete",
                actor=actor,
                before=before,
                after=None,
                reason=reason,
                created_at_utc=now_utc,
            )
            bump_write_seq(conn)
            return True
