"""SQLite repository for the accounts registry and holding_audit_log."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from ..connection import SqliteConnectionManager, utc_now_iso
from ..migrations import bump_write_seq


_UNSET = object()
_VALID_ACCOUNT_KINDS = frozenset({"standard", "broker_synced", "manual", "archived"})
_VALID_SYNC_MODES = frozenset({"futu_opend", "manual", "hybrid"})
_VALID_STATUSES = frozenset({"active", "archived"})


def _canonical_json(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def record_audit_log_in_tx(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    record_id: str,
    account: Optional[str],
    action: str,
    actor: str = "system",
    before: Any = None,
    after: Any = None,
    reason: Optional[str] = None,
    created_at_utc: Optional[str] = None,
) -> int:
    """Append one audit log entry inside an active write transaction."""
    cursor = conn.execute(
        """
        INSERT INTO holding_audit_log(
            entity_type, record_id, account, action, actor,
            before_json, after_json, reason, created_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entity_type,
            str(record_id),
            account,
            str(action),
            str(actor or "system"),
            _canonical_json(before),
            _canonical_json(after),
            reason,
            created_at_utc or utc_now_iso(),
        ),
    )
    return int(cursor.lastrowid or 0)


def ensure_account_in_tx(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    now_utc: Optional[str] = None,
) -> str:
    """Ensure an account row exists for FK integrity without mutating existing rows."""
    cleaned = str(account_id or "").strip()
    if not cleaned or len(cleaned) > 64:
        raise ValueError(f"invalid account_id: {account_id!r}")
    ts = now_utc or utc_now_iso()
    conn.execute(
        """
        INSERT OR IGNORE INTO accounts(
            account_id, display_name, account_kind, base_currency,
            sync_mode, nav_enabled, status, created_at_utc, updated_at_utc
        ) VALUES (?, ?, 'standard', 'CNY', 'manual', 1, 'active', ?, ?)
        """,
        (cleaned, cleaned, ts, ts),
    )
    return cleaned


def _row_to_account_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "account_id": str(row["account_id"]),
        "display_name": str(row["display_name"]),
        "account_kind": str(row["account_kind"]),
        "base_currency": str(row["base_currency"]),
        "sync_mode": str(row["sync_mode"]),
        "nav_enabled": bool(row["nav_enabled"]),
        "start_year": int(row["start_year"]) if row["start_year"] is not None else None,
        "online_sync_at_utc": row["online_sync_at_utc"],
        "manual_snapshot_at_utc": row["manual_snapshot_at_utc"],
        "status": str(row["status"]),
        "notes": row["notes"],
        "created_at_utc": str(row["created_at_utc"]),
        "updated_at_utc": str(row["updated_at_utc"]),
    }


class SqliteAccountsRepository:
    """CRUD repository for the ``accounts`` table."""

    def __init__(self, conn_manager: SqliteConnectionManager) -> None:
        self._conn_manager = conn_manager

    def get_account(self, account_id: str) -> Optional[dict[str, Any]]:
        cleaned = str(account_id or "").strip()
        if not cleaned:
            raise ValueError("account_id is required")
        with self._conn_manager.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE account_id = ?",
                (cleaned,),
            ).fetchone()
        return _row_to_account_dict(row) if row is not None else None

    def list_accounts(
        self,
        *,
        status: Optional[str] = None,
        include_archived: bool = True,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in _VALID_STATUSES:
            raise ValueError(f"invalid account status: {status!r}")
        sql = "SELECT * FROM accounts"
        params: list[Any] = []
        if status is not None:
            sql += " WHERE status = ?"
            params.append(status)
        elif not include_archived:
            sql += " WHERE status = 'active'"
        sql += " ORDER BY account_id ASC"
        with self._conn_manager.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_account_dict(row) for row in rows]

    def create_account(
        self,
        *,
        account_id: str,
        display_name: Optional[str] = None,
        account_kind: str = "standard",
        base_currency: str = "CNY",
        sync_mode: str = "manual",
        nav_enabled: bool = True,
        start_year: Optional[int] = None,
        status: str = "active",
        notes: Optional[str] = None,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned_id = str(account_id or "").strip()
        if not cleaned_id or len(cleaned_id) > 64:
            raise ValueError(f"invalid account_id: {account_id!r}")
        cleaned_name = str(display_name if display_name is not None else cleaned_id).strip()
        if not cleaned_name:
            raise ValueError("display_name must be non-empty")
        if account_kind not in _VALID_ACCOUNT_KINDS:
            raise ValueError(f"invalid account_kind: {account_kind!r}")
        cleaned_currency = str(base_currency or "").strip().upper()
        if not cleaned_currency.isascii() or not cleaned_currency.isalpha() or not 3 <= len(cleaned_currency) <= 5:
            raise ValueError(f"invalid base_currency: {base_currency!r}")
        if sync_mode not in _VALID_SYNC_MODES:
            raise ValueError(f"invalid sync_mode: {sync_mode!r}")
        if status not in _VALID_STATUSES:
            raise ValueError(f"invalid status: {status!r}")
        if start_year is not None:
            if isinstance(start_year, bool) or not (1990 <= int(start_year) <= 2100):
                raise ValueError(f"invalid start_year: {start_year!r}")
            start_year = int(start_year)

        with self._conn_manager.write_transaction() as conn:
            now_utc = utc_now_iso()
            conn.execute(
                """
                INSERT INTO accounts(
                    account_id, display_name, account_kind, base_currency,
                    sync_mode, nav_enabled, start_year, status, notes,
                    created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cleaned_id,
                    cleaned_name,
                    account_kind,
                    cleaned_currency,
                    sync_mode,
                    1 if nav_enabled else 0,
                    start_year,
                    status,
                    notes,
                    now_utc,
                    now_utc,
                ),
            )
            created = _row_to_account_dict(
                conn.execute("SELECT * FROM accounts WHERE account_id = ?", (cleaned_id,)).fetchone()
            )
            record_audit_log_in_tx(
                conn,
                entity_type="account",
                record_id=cleaned_id,
                account=cleaned_id,
                action="create",
                actor=actor,
                before=None,
                after=created,
                reason=reason,
                created_at_utc=now_utc,
            )
            bump_write_seq(conn)
            return created

    def update_account(
        self,
        account_id: str,
        *,
        display_name: Any = _UNSET,
        account_kind: Any = _UNSET,
        base_currency: Any = _UNSET,
        sync_mode: Any = _UNSET,
        nav_enabled: Any = _UNSET,
        start_year: Any = _UNSET,
        online_sync_at_utc: Any = _UNSET,
        manual_snapshot_at_utc: Any = _UNSET,
        status: Any = _UNSET,
        notes: Any = _UNSET,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned_id = str(account_id or "").strip()
        if not cleaned_id:
            raise ValueError("account_id is required")
        updates: dict[str, Any] = {}
        if display_name is not _UNSET:
            text = str(display_name or "").strip()
            if not text:
                raise ValueError("display_name must be non-empty")
            updates["display_name"] = text
        if account_kind is not _UNSET:
            if account_kind not in _VALID_ACCOUNT_KINDS:
                raise ValueError(f"invalid account_kind: {account_kind!r}")
            updates["account_kind"] = account_kind
        if base_currency is not _UNSET:
            cleaned_currency = str(base_currency or "").strip().upper()
            if not cleaned_currency.isascii() or not cleaned_currency.isalpha() or not 3 <= len(cleaned_currency) <= 5:
                raise ValueError(f"invalid base_currency: {base_currency!r}")
            updates["base_currency"] = cleaned_currency
        if sync_mode is not _UNSET:
            if sync_mode not in _VALID_SYNC_MODES:
                raise ValueError(f"invalid sync_mode: {sync_mode!r}")
            updates["sync_mode"] = sync_mode
        if nav_enabled is not _UNSET:
            updates["nav_enabled"] = 1 if bool(nav_enabled) else 0
        if start_year is not _UNSET:
            if start_year is not None:
                if isinstance(start_year, bool) or not (1990 <= int(start_year) <= 2100):
                    raise ValueError(f"invalid start_year: {start_year!r}")
                start_year = int(start_year)
            updates["start_year"] = start_year
        if online_sync_at_utc is not _UNSET:
            updates["online_sync_at_utc"] = online_sync_at_utc
        if manual_snapshot_at_utc is not _UNSET:
            updates["manual_snapshot_at_utc"] = manual_snapshot_at_utc
        if status is not _UNSET:
            if status not in _VALID_STATUSES:
                raise ValueError(f"invalid status: {status!r}")
            updates["status"] = status
        if notes is not _UNSET:
            updates["notes"] = notes

        with self._conn_manager.write_transaction() as conn:
            existing_row = conn.execute(
                "SELECT * FROM accounts WHERE account_id = ?",
                (cleaned_id,),
            ).fetchone()
            if existing_row is None:
                raise KeyError(f"account not found: {cleaned_id}")
            before = _row_to_account_dict(existing_row)
            if not updates:
                return before
            now_utc = utc_now_iso()
            updates["updated_at_utc"] = now_utc
            set_clause = ", ".join(f"{col} = ?" for col in updates)
            conn.execute(
                f"UPDATE accounts SET {set_clause} WHERE account_id = ?",
                [*updates.values(), cleaned_id],
            )
            after = _row_to_account_dict(
                conn.execute("SELECT * FROM accounts WHERE account_id = ?", (cleaned_id,)).fetchone()
            )
            record_audit_log_in_tx(
                conn,
                entity_type="account",
                record_id=cleaned_id,
                account=cleaned_id,
                action="update",
                actor=actor,
                before=before,
                after=after,
                reason=reason,
                created_at_utc=now_utc,
            )
            bump_write_seq(conn)
            return after

    def list_audit_logs(
        self,
        *,
        entity_type: Optional[str] = None,
        record_id: Optional[str] = None,
        account: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if entity_type is not None:
            clauses.append("entity_type = ?")
            params.append(entity_type)
        if record_id is not None:
            clauses.append("record_id = ?")
            params.append(record_id)
        if account is not None:
            clauses.append("account = ?")
            params.append(account)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._conn_manager.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM holding_audit_log{where} ORDER BY audit_id DESC LIMIT ?",
                [*params, max(1, int(limit))],
            ).fetchall()
        return [
            {
                "audit_id": int(row["audit_id"]),
                "entity_type": str(row["entity_type"]),
                "record_id": str(row["record_id"]),
                "account": row["account"],
                "action": str(row["action"]),
                "actor": str(row["actor"]),
                "before": json.loads(row["before_json"]) if row["before_json"] else None,
                "after": json.loads(row["after_json"]) if row["after_json"] else None,
                "reason": row["reason"],
                "created_at_utc": str(row["created_at_utc"]),
            }
            for row in rows
        ]
