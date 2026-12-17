"""Schema migration runner, write_seq monotonicity, and read-only verification."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from .connection import SqliteConnectionManager, utc_now_iso
from .schema import (
    SCHEMA_TABLES,
    SCHEMA_VERSION,
    V1_SCHEMA_DDL,
    V2_SCHEMA_MIGRATION_DDL,
    snapshot_sqlite_schema,
    verify_sqlite_schema_matches,
)

REQUIRED_PORTFOLIO_INDEXES: tuple[str, ...] = (
    "idx_account_group_members_account",
    "idx_holdings_account_broker",
    "idx_holdings_account_type",
    "idx_holdings_asset_id",
    "idx_cash_flow_account_date",
    "idx_cash_flow_account_broker",
    "idx_cash_flow_manual_scope",
    "idx_nav_history_account_date_desc",
    "idx_holdings_snapshot_account_asof",
    "idx_tx_archive_account_date",
    "idx_holding_audit_entity",
    "idx_holding_audit_account",
    "idx_effect_apply_receipts_futu_posting",
)

REQUIRED_DB_META_KEYS: tuple[str, ...] = (
    "schema_version",
    "write_seq",
    "database_id",
    "created_at_utc",
)


@dataclass(frozen=True)
class SqliteMigration:
    version: int
    migration_id: str
    description: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


MIGRATIONS: tuple[SqliteMigration, ...] = (
    SqliteMigration(
        version=1,
        migration_id="0001_v1_primary_schema",
        description="Initial 12-table portfolio SQLite primary schema",
        sql=V1_SCHEMA_DDL,
    ),
    SqliteMigration(2, "0002_lossless_source_timestamps", "Lossless source audit timestamps", V2_SCHEMA_MIGRATION_DDL),
)


def _split_ddl_statements(sql: str) -> list[str]:
    """Split a DDL script into individual statements for execution inside BEGIN IMMEDIATE."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buffer.append(line)
        candidate = "\n".join(buffer)
        if sqlite3.complete_statement(candidate):
            stmt = candidate.strip()
            if stmt:
                statements.append(stmt)
            buffer.clear()
    if buffer:
        leftover = "\n".join(buffer).strip()
        if leftover:
            statements.append(leftover)
    return statements


def _set_meta_if_absent(conn: sqlite3.Connection, key: str, value: str, now_utc: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO db_meta(key, value, updated_at_utc) VALUES (?, ?, ?)",
        (key, value, now_utc),
    )


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM db_meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else None


def _read_schema_version(conn: sqlite3.Connection) -> int:
    """Keep damaged metadata within the schema verifier's RuntimeError contract."""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'db_meta'"
    ).fetchone() is None:
        raise RuntimeError("SQLite database is missing required db_meta table")
    try:
        raw_version = get_meta(conn, "schema_version")
        return int(raw_version)
    except (sqlite3.DatabaseError, TypeError, ValueError) as exc:
        raise RuntimeError("SQLite database has invalid db_meta.schema_version") from exc


def get_write_seq(conn: sqlite3.Connection) -> int:
    raw = get_meta(conn, "write_seq")
    if raw is None:
        raise RuntimeError("SQLite db_meta is missing required write_seq")
    try:
        seq = int(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"SQLite db_meta has invalid write_seq: {raw!r}") from exc
    if seq < 0:
        raise RuntimeError(f"SQLite db_meta has negative write_seq: {seq}")
    return seq


@lru_cache(maxsize=None)
def _expected_portfolio_schema_spec(target_version: int = SCHEMA_VERSION) -> dict[str, Any]:
    ref_conn = sqlite3.connect(":memory:")
    ref_conn.row_factory = sqlite3.Row
    try:
        for migration in MIGRATIONS:
            if migration.version <= target_version:
                for statement in _split_ddl_statements(migration.sql):
                    ref_conn.execute(statement)
        return snapshot_sqlite_schema(ref_conn)
    finally:
        ref_conn.close()


def _verify_portfolio_objects_and_meta(conn: sqlite3.Connection, label: str, target_version: int = SCHEMA_VERSION) -> tuple[int, str]:
    """Verify all required portfolio tables, columns, affinities/constraints/defaults, indexes, predicates, and db_meta entries."""
    expected = _expected_portfolio_schema_spec(target_version)
    actual = snapshot_sqlite_schema(conn)
    verify_sqlite_schema_matches(
        actual,
        expected,
        label=f"SQLite database {label}",
        required_tables=SCHEMA_TABLES,
        required_indexes=REQUIRED_PORTFOLIO_INDEXES,
    )

    # Verify required db_meta keys exist and are valid.
    meta = {
        str(row["key"]): str(row["value"])
        for row in conn.execute("SELECT key, value FROM db_meta").fetchall()
    }
    missing_meta = [key for key in REQUIRED_DB_META_KEYS if not str(meta.get(key) or "").strip()]
    if missing_meta:
        raise RuntimeError(
            f"SQLite database {label} is missing required db_meta keys: {missing_meta}"
        )
    if meta["schema_version"] != str(target_version):
        raise RuntimeError(
            f"SQLite database {label} db_meta.schema_version mismatch: "
            f"expected={target_version}, actual={meta['schema_version']!r}"
        )
    write_seq = get_write_seq(conn)
    database_id = meta["database_id"].strip()
    return write_seq, database_id


def bump_write_seq(conn: sqlite3.Connection) -> int:
    """Atomically increment ``db_meta.write_seq`` within an active write transaction."""
    now_utc = utc_now_iso()
    current = get_write_seq(conn)
    next_seq = current + 1
    conn.execute(
        """
        INSERT INTO db_meta(key, value, updated_at_utc)
        VALUES ('write_seq', ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_at_utc = excluded.updated_at_utc
        """,
        (str(next_seq), now_utc),
    )
    return next_seq


def apply_migrations(conn_manager: SqliteConnectionManager) -> dict[str, Any]:
    """Initialize or migrate ``portfolio.sqlite3`` atomically and fail closed on drift."""
    applied_now: list[int] = []
    with conn_manager.write_transaction() as conn:
        now_utc = utc_now_iso()
        preexisting_tables = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        has_migrations_table = "schema_migrations" in preexisting_tables
        if preexisting_tables and not has_migrations_table:
            raise RuntimeError(
                "SQLite database has pre-existing tables without schema_migrations: "
                f"{sorted(preexisting_tables)}"
            )
        if not has_migrations_table:
            existing_rows = []
        else:
            existing_rows = conn.execute(
                "SELECT version, migration_id, checksum FROM schema_migrations ORDER BY version ASC"
            ).fetchall()
        existing_by_version = {
            int(row["version"]): (str(row["migration_id"]), str(row["checksum"]))
            for row in existing_rows
        }

        known_versions = {m.version for m in MIGRATIONS}
        unknown_versions = sorted(set(existing_by_version) - known_versions)
        if unknown_versions:
            raise RuntimeError(
                f"unsupported SQLite schema migration version(s): {unknown_versions}; "
                f"max supported={SCHEMA_VERSION}"
            )

        if sorted(existing_by_version) != list(range(1, max(existing_by_version, default=0) + 1)):
            raise RuntimeError("SQLite schema migration versions must form a continuous prefix")

        if existing_by_version:
            existing_version = max(existing_by_version)
            if _read_schema_version(conn) != existing_version:
                raise RuntimeError("SQLite db_meta.schema_version mismatch with migration history")

        for migration in MIGRATIONS:
            existing = existing_by_version.get(migration.version)
            if existing is not None:
                existing_id, existing_checksum = existing
                if existing_id != migration.migration_id or existing_checksum != migration.checksum:
                    raise RuntimeError(
                        f"SQLite schema migration checksum/id mismatch at version {migration.version}: "
                        f"db=({existing_id}, {existing_checksum}), "
                        f"expected=({migration.migration_id}, {migration.checksum})"
                    )
                continue
            for statement in _split_ddl_statements(migration.sql):
                conn.execute(statement)
            conn.execute(
                """
                INSERT INTO schema_migrations(version, migration_id, description, checksum, applied_at_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    migration.version,
                    migration.migration_id,
                    migration.description,
                    migration.checksum,
                    now_utc,
                ),
            )
            applied_now.append(migration.version)

        # Only seed initial db_meta on a fresh v1 migration; never silently re-seed
        # missing metadata (such as write_seq) on an already-migrated drifted database.
        if 1 in applied_now:
            _set_meta_if_absent(conn, "schema_version", str(SCHEMA_VERSION), now_utc)
            _set_meta_if_absent(conn, "write_seq", "0", now_utc)
            _set_meta_if_absent(conn, "database_id", uuid.uuid4().hex, now_utc)
            _set_meta_if_absent(conn, "created_at_utc", now_utc, now_utc)

        if applied_now and 1 not in applied_now:
            conn.execute("UPDATE db_meta SET value = ?, updated_at_utc = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION), now_utc))

        write_seq, database_id = _verify_portfolio_objects_and_meta(
            conn,
            str(conn_manager.resolved_db_path),
        )

    if conn_manager.db_path.exists():
        os.chmod(conn_manager.db_path, 0o600)

    return {
        "db_path": str(conn_manager.resolved_db_path),
        "schema_version": SCHEMA_VERSION,
        "applied_versions": applied_now,
        "write_seq": write_seq,
        "database_id": database_id,
    }


def verify_schema_readonly(db_path: Path | str) -> dict[str, Any]:
    """Independently open a SQLite DB read-only and verify integrity, FKs, and schema."""
    resolved = Path(db_path).expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"SQLite database not found: {resolved}")
    conn = sqlite3.connect(
        f"{resolved.as_uri()}?mode=ro",
        uri=True,
        timeout=10,
        isolation_level=None,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
        integrity_values = [str(row[0]) for row in integrity_rows]
        if integrity_values != ["ok"]:
            raise RuntimeError(
                f"SQLite integrity_check failed for {resolved}: {integrity_values}"
            )
        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_rows:
            raise RuntimeError(
                f"SQLite foreign_key_check failed for {resolved}: {len(fk_rows)} violation(s)"
            )
        db_version = _read_schema_version(conn)
        if not 1 <= db_version <= SCHEMA_VERSION:
            raise RuntimeError(f"Unsupported SQLite schema version {db_version}")
        write_seq, database_id = _verify_portfolio_objects_and_meta(conn, str(resolved), db_version)
        applied = conn.execute(
            "SELECT version, migration_id, checksum FROM schema_migrations ORDER BY version ASC"
        ).fetchall()
        applied_map = {
            int(row["version"]): (str(row["migration_id"]), str(row["checksum"]))
            for row in applied
        }
        if set(applied_map) != set(range(1, db_version + 1)):
            raise RuntimeError("SQLite schema migration versions must form a continuous prefix")
        for migration in MIGRATIONS:
            if migration.version > db_version:
                continue
            recorded = applied_map.get(migration.version)
            if recorded != (migration.migration_id, migration.checksum):
                raise RuntimeError(
                    f"SQLite migration mismatch at version {migration.version} in {resolved}"
                )
        extra_versions = sorted(set(applied_map) - {m.version for m in MIGRATIONS})
        if extra_versions:
            raise RuntimeError(
                f"Unsupported future SQLite schema version(s) {extra_versions} in {resolved}"
            )
        return {
            "ok": True,
            "db_path": str(resolved),
            "integrity_check": "ok",
            "foreign_key_check": "ok",
            "schema_version": db_version,
            "write_seq": write_seq,
            "database_id": database_id,
        }
    finally:
        conn.close()
