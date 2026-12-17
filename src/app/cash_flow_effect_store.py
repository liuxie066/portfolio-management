"""Durable SQLite workflow state for confirmed cash-flow holding effects.

Feishu remains authoritative for ``cash_flow`` and ``holdings`` facts.  This
store only owns discovery/version state, confirmations, fingerprints, scan
runs, and receipt delivery evidence.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
import re
from typing import Any, Dict, Iterable, Mapping, Optional

from src import config
from src.process_lock import host_quiesce_shared, resolve_quiesce_data_dir
from src.storage.sqlite.schema import (
    snapshot_sqlite_schema,
    verify_sqlite_schema_matches,
)
from src.time_utils import bj_now_naive


SCHEMA_VERSION = "1"
HASH_CONTRACT_VERSION = "cash-flow-effects.v1"
KNOWN_HASH_CONTRACTS = frozenset({HASH_CONTRACT_VERSION})
TERMINAL_STATES = {"applied", "record_only"}
UNRESOLVED_STATES = {
    "scheduled",
    "pending",
    "blocked",
    "previewed",
    "stale",
    "applying",
    "compensation_pending",
}
KNOWN_STATES = TERMINAL_STATES | UNRESOLVED_STATES | {
    "superseded",
    "superseded_by_cash_flow",
}
JSON_COLUMNS = {
    "source_json": "source",
    "before_json": "before",
    "targets_json": "targets",
    "warnings_json": "warnings",
    "confirmation_json": "confirmation",
}


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def compute_effect_source_hash(
    source: Mapping[str, Any],
    *,
    contract_version: str = HASH_CONTRACT_VERSION,
) -> str:
    """Compute the versioned canonical source_hash for a cash_flow_effects row."""
    contract = str(contract_version or "").strip()
    if contract == HASH_CONTRACT_VERSION:
        return sha256_json({"contract": contract, "source": dict(source)})
    raise ValueError(f"unsupported cash-flow effect hash_contract_version: {contract!r}")


def verify_effect_source_digest(
    *,
    effect_id: str,
    hash_contract_version: str,
    source_hash: str,
    source_json: Any,
    row_columns: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Decode source_json, recompute its versioned source_hash, and verify consistency."""
    contract = str(hash_contract_version or "").strip()
    if contract not in KNOWN_HASH_CONTRACTS:
        raise ValueError(
            f"unsupported hash_contract_version for effect_id={effect_id}: {contract!r}"
        )
    if isinstance(source_json, Mapping):
        decoded = dict(source_json)
    else:
        try:
            decoded = json.loads(str(source_json))
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"corrupt source_json for effect_id={effect_id}: {exc}") from exc
    if not isinstance(decoded, dict):
        raise ValueError(f"source_json must be an object for effect_id={effect_id}")
    expected_hash = compute_effect_source_hash(decoded, contract_version=contract)
    if str(source_hash or "") != expected_hash:
        raise ValueError(
            f"source_hash mismatch for effect_id={effect_id}: "
            f"stored={source_hash!r}, recomputed={expected_hash!r}"
        )
    if row_columns is not None:
        expected_cols = {
            "record_id": str(decoded.get("record_id") or ""),
            "account": str(decoded.get("account") or ""),
            "broker": str(decoded.get("broker") or ""),
            "currency": str(decoded.get("currency") or ""),
            "signed_amount": str(decoded.get("signed_amount") or "0"),
            "flow_date": str(decoded.get("flow_date") or ""),
        }
        for col_name, exp_val in expected_cols.items():
            if col_name in row_columns and str(row_columns[col_name] or "") != exp_val:
                raise ValueError(
                    f"cash_flow_effects column {col_name} disagrees with source_json "
                    f"for effect_id={effect_id}: row={row_columns[col_name]!r}, "
                    f"source={exp_val!r}"
                )
    return decoded


_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_strict_iso_date(value: str | date, *, label: str = "cutover_date") -> date:
    """Parse an exact YYYY-MM-DD date or pure date object; reject timestamps and trailing junk."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise ValueError(f"invalid {label}: {value!r}; expected YYYY-MM-DD")
    text = value.strip()
    if not _STRICT_ISO_DATE_RE.fullmatch(text):
        raise ValueError(f"invalid {label}: {value!r}; expected exact YYYY-MM-DD")
    return date.fromisoformat(text)


@lru_cache(maxsize=1)
def _expected_effects_schema() -> dict[str, Any]:
    ref_conn = sqlite3.connect(":memory:")
    try:
        CashFlowEffectStore._create_schema(ref_conn)
        return snapshot_sqlite_schema(ref_conn)
    finally:
        ref_conn.close()


def verify_effects_schema_readonly(
    conn: sqlite3.Connection,
    label: str = "cash_flow_effects.sqlite3",
) -> dict[str, str]:
    """Verify cash_flow_effects tables, column affinities/constraints/defaults, indexes, unique constraints, and effect_meta."""
    expected = _expected_effects_schema()
    actual = snapshot_sqlite_schema(conn)
    verify_sqlite_schema_matches(actual, expected, label=label)

    effect_meta = {
        str(row[0]): str(row[1])
        for row in conn.execute("SELECT key, value FROM effect_meta").fetchall()
    }
    if effect_meta.get("schema_version") != SCHEMA_VERSION:
        raise RuntimeError(
            f"{label} unsupported schema_version: {effect_meta.get('schema_version')}"
        )
    cutover_date = str(effect_meta.get("cutover_date") or "").strip()
    if not cutover_date:
        raise RuntimeError(f"{label} lacks cutover_date")
    parse_strict_iso_date(cutover_date, label="cutover_date")
    database_id = str(effect_meta.get("database_id") or "").strip()
    if not database_id:
        raise RuntimeError(f"{label} lacks database_id")
    return {
        "schema_version": SCHEMA_VERSION,
        "cutover_date": cutover_date,
        "database_id": database_id,
    }


class EffectApplyingProtectedError(RuntimeError):
    """Raised when a mutation tries to supersede or overwrite an applying effect."""

    def __init__(
        self,
        message: str,
        *,
        effect_id: str | None = None,
        effect_kind: str | None = None,
        record_id: str | None = None,
    ) -> None:
        self.code = "EFFECT_APPLYING_IN_PROGRESS"
        self.effect_id = effect_id
        self.effect_kind = effect_kind
        self.record_id = record_id
        super().__init__(message)


class CashFlowEffectStore:
    """Single-host durable store; normal construction never creates a database."""

    def __init__(
        self,
        db_path: Optional[str | Path] = None,
        *,
        read_only: bool = False,
        data_dir: Optional[str | Path] = None,
    ):
        self.db_path = self.resolve_db_path(db_path)
        self.read_only = read_only
        self._explicit_data_dir = Path(data_dir).expanduser() if data_dir is not None else None
        self._transaction_state = threading.local()
        if not self.db_path.exists():
            raise RuntimeError(
                "cash-flow effect database is not initialized: "
                f"{self.db_path}; run `pm cash-flow effects init --cutover-date YYYY-MM-DD --confirm`"
            )
        self._validate_database()

    @staticmethod
    def resolve_db_path(db_path: Optional[str | Path] = None) -> Path:
        configured = db_path or config.get("cash_flow.effects.db_path")
        path = Path(configured).expanduser() if configured else (
            config.get_data_dir() / "cash_flow_effects.sqlite3"
        )
        return path if path.is_absolute() else config.get_data_dir() / path

    @classmethod
    def initialize(
        cls,
        *,
        cutover_date: str | date,
        db_path: Optional[str | Path] = None,
        data_dir: Optional[str | Path] = None,
    ) -> "CashFlowEffectStore":
        parsed_cutover = parse_strict_iso_date(cutover_date, label="cutover_date").isoformat()
        path = cls.resolve_db_path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        quiesce_root = resolve_quiesce_data_dir(
            path.parent,
            data_dir=Path(data_dir).expanduser() if data_dir is not None else None,
        )
        try:
            with host_quiesce_shared(data_dir=quiesce_root):
                conn = cls._connect_path(path)
                try:
                    with conn:
                        cls._create_schema(conn)
                        cls._set_meta_if_absent(conn, "schema_version", SCHEMA_VERSION)
                        cls._set_meta_if_absent(conn, "cutover_date", parsed_cutover)
                        cls._set_meta_if_absent(conn, "database_id", uuid.uuid4().hex)
                        stored = cls._get_meta(conn, "cutover_date")
                        if stored != parsed_cutover:
                            raise RuntimeError(
                                "cash-flow effect cutover_date is immutable: "
                                f"database={stored}, requested={parsed_cutover}"
                            )
                finally:
                    conn.close()
        except sqlite3.DatabaseError as exc:
            raise RuntimeError(f"cash-flow effect database initialization failed: {path}: {exc}") from exc
        path.chmod(0o600)
        return cls(path, data_dir=data_dir)

    @staticmethod
    def _connect_path(path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _quiesce_data_dir(self) -> Path:
        return resolve_quiesce_data_dir(self.db_path.parent, data_dir=self._explicit_data_dir)

    @contextmanager
    def _connect(self):
        if not self.db_path.exists():
            raise RuntimeError(f"cash-flow effect database disappeared: {self.db_path}")
        active = getattr(self._transaction_state, "connection", None)
        if active is not None:
            yield active
            return
        quiesce_cm = (
            nullcontext()
            if self.read_only
            else host_quiesce_shared(data_dir=self._quiesce_data_dir())
        )
        with quiesce_cm:
            try:
                if self.read_only:
                    conn = sqlite3.connect(
                        self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10,
                    )
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA query_only = ON")
                else:
                    conn = self._connect_path(self.db_path)
            except sqlite3.Error as exc:
                raise RuntimeError(
                    f"cash-flow effect database unavailable: {self.db_path}: {exc}"
                ) from exc
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @contextmanager
    def transaction(self):
        """Make nested store operations one SQLite transaction."""
        if self.read_only:
            raise RuntimeError("read-only cash-flow effect store")
        if getattr(self._transaction_state, "connection", None) is not None:
            raise RuntimeError("nested cash-flow effect transactions are not supported")
        if not self.db_path.exists():
            raise RuntimeError(f"cash-flow effect database disappeared: {self.db_path}")
        with host_quiesce_shared(data_dir=self._quiesce_data_dir()):
            conn = self._connect_path(self.db_path)
            self._transaction_state.connection = conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                self._transaction_state.connection = None
                conn.close()

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS effect_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cash_flow_effects (
                effect_id TEXT PRIMARY KEY,
                effect_kind TEXT NOT NULL,
                hash_contract_version TEXT NOT NULL,
                record_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                source_hash TEXT NOT NULL,
                source_json TEXT NOT NULL,
                state TEXT NOT NULL,
                mode TEXT NOT NULL,
                account TEXT NOT NULL,
                broker TEXT NOT NULL,
                currency TEXT NOT NULL,
                signed_amount TEXT NOT NULL,
                flow_date TEXT NOT NULL,
                target_source TEXT,
                before_json TEXT,
                targets_json TEXT,
                preview_hash TEXT,
                warnings_json TEXT,
                confirmation_json TEXT,
                compensation_task_id TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(effect_kind, record_id, version)
            );
            CREATE INDEX IF NOT EXISTS idx_cash_flow_effects_latest
            ON cash_flow_effects(effect_kind, record_id, version DESC);
            CREATE INDEX IF NOT EXISTS idx_cash_flow_effects_account
            ON cash_flow_effects(account, state, flow_date);
            CREATE TABLE IF NOT EXISTS cash_flow_effect_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                effect_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(effect_id) REFERENCES cash_flow_effects(effect_id)
            );
            CREATE TABLE IF NOT EXISTS cash_flow_scan_runs (
                scan_run_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                status TEXT NOT NULL,
                source_record_count INTEGER,
                source_digest TEXT,
                added_count INTEGER NOT NULL DEFAULT 0,
                changed_count INTEGER NOT NULL DEFAULT 0,
                deleted_count INTEGER NOT NULL DEFAULT 0,
                blocked_count INTEGER NOT NULL DEFAULT 0,
                error TEXT
            );
            CREATE TABLE IF NOT EXISTS cash_holding_fingerprints (
                holding_identity TEXT PRIMARY KEY,
                holding_record_id TEXT,
                last_confirmed_amount TEXT,
                last_confirmed_hash TEXT,
                last_observed_amount TEXT,
                last_observed_hash TEXT,
                confirmed_by_effect_id TEXT,
                observed_at TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cash_flow_fx_confirmations (
                confirmation_id TEXT PRIMARY KEY,
                record_id TEXT NOT NULL,
                source_hash TEXT NOT NULL,
                exchange_rate TEXT NOT NULL,
                exchange_rate_date TEXT NOT NULL,
                exchange_rate_source TEXT NOT NULL,
                exchange_rate_evidence_type TEXT NOT NULL,
                cny_amount TEXT NOT NULL,
                confirmation_json TEXT NOT NULL,
                confirmed_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_cash_flow_fx_confirmations_record
            ON cash_flow_fx_confirmations(record_id, confirmed_at DESC);
            CREATE TABLE IF NOT EXISTS cash_flow_effect_receipts (
                receipt_key TEXT PRIMARY KEY,
                receipt_type TEXT NOT NULL,
                effect_id TEXT,
                scan_run_id TEXT,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                message_id TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )

    def _validate_database(self) -> None:
        try:
            with self._connect() as conn:
                integrity = conn.execute("PRAGMA quick_check").fetchone()
                if not integrity or integrity[0] != "ok":
                    raise RuntimeError(
                        f"cash-flow effect database integrity check failed: {integrity}"
                    )
                version = self._get_meta(conn, "schema_version")
                if version != SCHEMA_VERSION:
                    raise RuntimeError(
                        f"unsupported cash-flow effect schema version: {version}; "
                        f"expected {SCHEMA_VERSION}"
                    )
                if not self._get_meta(conn, "cutover_date"):
                    raise RuntimeError("cash-flow effect database lacks immutable cutover_date")
        except sqlite3.DatabaseError as exc:
            raise RuntimeError(
                f"cash-flow effect database is corrupt: {self.db_path}: {exc}"
            ) from exc

    @staticmethod
    def _parse_date(value: str | date) -> date:
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value)[:10])

    @staticmethod
    def _get_meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
        row = conn.execute("SELECT value FROM effect_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    @staticmethod
    def _set_meta_if_absent(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO effect_meta(key, value, updated_at) VALUES (?, ?, ?)",
            (key, value, bj_now_naive().isoformat()),
        )

    @property
    def cutover_date(self) -> date:
        with self._connect() as conn:
            raw = self._get_meta(conn, "cutover_date")
        if not raw:
            raise RuntimeError("cash-flow effect database lacks cutover_date")
        return date.fromisoformat(raw)

    def assert_cutover(self, configured: str | date | None) -> date:
        if configured in (None, ""):
            raise RuntimeError(
                "cash-flow effect cutover config is missing after database activation"
            )
        requested = parse_strict_iso_date(configured, label="configured cutover_date")
        stored = self.cutover_date
        if requested != stored:
            raise RuntimeError(
                "cash-flow effect cutover_date is immutable: "
                f"database={stored.isoformat()}, configured={requested.isoformat()}"
            )
        return stored

    def integrity_check(self) -> Dict[str, Any]:
        self._validate_database()
        with self._connect() as conn:
            database_id = self._get_meta(conn, "database_id")
        return {
            "ok": True,
            "db_path": str(self.db_path),
            "schema_version": SCHEMA_VERSION,
            "cutover_date": self.cutover_date.isoformat(),
            "database_id": database_id,
        }

    def backup(self, destination: str | Path) -> Dict[str, Any]:
        """Create a consistent SQLite online backup; never overwrite a file."""
        target = Path(destination).expanduser()
        if not target.is_absolute():
            target = Path.cwd() / target
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise RuntimeError(f"cash-flow effect backup already exists: {target}") from exc
        os.close(descriptor)
        try:
            with self._connect() as source, sqlite3.connect(target) as output:
                source.backup(output)
            verification = CashFlowEffectStore(target).integrity_check()
        except Exception:
            # Keep a failed artifact for investigation; never hide it by deleting.
            raise
        return {
            "success": True,
            "source": str(self.db_path),
            "destination": str(target),
            "verification": verification,
        }

    def create_version(
        self,
        *,
        source: Dict[str, Any],
        source_hash: str,
        state: str,
        mode: str,
        effect_kind: str = "cash_flow",
        event_type: str = "discovered",
    ) -> Dict[str, Any]:
        if state not in KNOWN_STATES:
            raise ValueError(f"unknown cash-flow effect state: {state}")
        record_id = str(source["record_id"])
        now = bj_now_naive().isoformat()
        tx_cm = (
            nullcontext()
            if getattr(self._transaction_state, "connection", None) is not None
            else self.transaction()
        )
        with tx_cm, self._connect() as conn:
            latest = conn.execute(
                """
                SELECT * FROM cash_flow_effects
                WHERE effect_kind = ? AND record_id = ?
                ORDER BY version DESC LIMIT 1
                """,
                (effect_kind, record_id),
            ).fetchone()
            if latest and str(latest["source_hash"]) == source_hash:
                return self._decode(latest)
            if latest and str(latest["state"]) == "applying":
                raise EffectApplyingProtectedError(
                    "EFFECT_APPLYING_IN_PROGRESS: cannot supersede applying effect "
                    f"{latest['effect_id']} ({effect_kind}/{record_id})",
                    effect_id=str(latest["effect_id"]),
                    effect_kind=effect_kind,
                    record_id=record_id,
                )
            version = int(latest["version"]) + 1 if latest else 1
            effect_id = f"cfe_{uuid.uuid4().hex}"
            conn.execute(
                """
                INSERT INTO cash_flow_effects(
                    effect_id, effect_kind, hash_contract_version, record_id,
                    version, source_hash, source_json, state, mode, account,
                    broker, currency, signed_amount, flow_date, created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    effect_id,
                    effect_kind,
                    HASH_CONTRACT_VERSION,
                    record_id,
                    version,
                    source_hash,
                    canonical_json(source),
                    state,
                    mode,
                    str(source.get("account") or ""),
                    str(source.get("broker") or ""),
                    str(source.get("currency") or ""),
                    str(source.get("signed_amount") or "0"),
                    str(source.get("flow_date") or ""),
                    now,
                    now,
                ),
            )
            if latest and latest["state"] in UNRESOLVED_STATES:
                cursor = conn.execute(
                    """
                    UPDATE cash_flow_effects SET state = 'superseded', updated_at = ?
                    WHERE effect_id = ? AND state = ? AND state != 'applying'
                    """,
                    (now, latest["effect_id"], str(latest["state"])),
                )
                if cursor.rowcount != 1:
                    current = conn.execute(
                        "SELECT state, effect_kind, record_id FROM cash_flow_effects WHERE effect_id = ?",
                        (latest["effect_id"],),
                    ).fetchone()
                    if current is not None and str(current["state"]) == "applying":
                        raise EffectApplyingProtectedError(
                            "EFFECT_APPLYING_IN_PROGRESS: cannot supersede applying effect "
                            f"{latest['effect_id']} ({effect_kind}/{record_id})",
                            effect_id=str(latest["effect_id"]),
                            effect_kind=effect_kind,
                            record_id=record_id,
                        )
                    raise RuntimeError(
                        f"cash-flow effect supersede conflict: effect_id={latest['effect_id']}, "
                        f"expected_state={latest['state']}, "
                        f"current_state={current['state'] if current else 'missing'}"
                    )
                self._append_event(
                    conn,
                    str(latest["effect_id"]),
                    "superseded",
                    {"superseded_by": effect_id},
                )
            self._append_event(
                conn,
                effect_id,
                event_type,
                {"source_hash": source_hash, "mode": mode, "effect_kind": effect_kind},
            )
            created = conn.execute(
                "SELECT * FROM cash_flow_effects WHERE effect_id = ?",
                (effect_id,),
            ).fetchone()
            return self._decode(created) if created else {}

    def update_effect(
        self,
        effect_id: str,
        *,
        state: Optional[str] = None,
        fields: Optional[Dict[str, Any]] = None,
        event_type: str,
        event_payload: Optional[Dict[str, Any]] = None,
        expected_states: Optional[Iterable[str]] = None,
        expected_preview_hash: Optional[str] = None,
        allow_applying_transition: bool = False,
    ) -> Dict[str, Any]:
        if state is not None and state not in KNOWN_STATES:
            raise ValueError(f"unknown cash-flow effect state: {state}")
        values: Dict[str, Any] = dict(fields or {})
        if state is not None:
            values["state"] = state
        values["updated_at"] = bj_now_naive().isoformat()
        allowed = {
            "state",
            "target_source",
            "before_json",
            "targets_json",
            "preview_hash",
            "warnings_json",
            "confirmation_json",
            "compensation_task_id",
            "last_error",
            "updated_at",
        }
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"unsupported cash-flow effect fields: {sorted(unknown)}")
        for key in set(JSON_COLUMNS) & set(values):
            values[key] = canonical_json(values[key]) if values[key] is not None else None
        assignments = ", ".join(f"{key} = ?" for key in values)
        params = list(values.values())
        where = "effect_id = ?"
        params.append(effect_id)
        if not allow_applying_transition:
            where += " AND state != 'applying'"
        expected = tuple(expected_states or ())
        if expected:
            where += f" AND state IN ({','.join('?' for _ in expected)})"
            params.extend(expected)
        if expected_preview_hash is not None:
            where += " AND preview_hash = ?"
            params.append(str(expected_preview_hash))
        with self._connect() as conn:
            cursor = conn.execute(
                f"UPDATE cash_flow_effects SET {assignments} WHERE {where}",
                params,
            )
            if cursor.rowcount != 1:
                current = conn.execute(
                    "SELECT state, effect_kind, record_id, preview_hash FROM cash_flow_effects WHERE effect_id = ?",
                    (effect_id,),
                ).fetchone()
                if (
                    current is not None
                    and str(current["state"]) == "applying"
                    and not allow_applying_transition
                ):
                    raise EffectApplyingProtectedError(
                        "EFFECT_APPLYING_IN_PROGRESS: cannot mutate applying effect "
                        f"{effect_id} without allow_applying_transition=True",
                        effect_id=effect_id,
                        effect_kind=str(current["effect_kind"]),
                        record_id=str(current["record_id"]),
                    )
                if (
                    expected_preview_hash is not None
                    and current is not None
                    and (not expected or str(current["state"]) in expected)
                    and str(current["preview_hash"] or "") != str(expected_preview_hash)
                ):
                    raise ValueError(
                        "preview hash is stale; review and confirm again"
                    )
                raise RuntimeError(
                    f"cash-flow effect state conflict: effect_id={effect_id}, "
                    f"state={current['state'] if current else 'missing'}, "
                    f"expected={list(expected)}"
                )
            self._append_event(conn, effect_id, event_type, event_payload or {})
        return self.get_effect(effect_id) or {}

    @staticmethod
    def _append_event(
        conn: sqlite3.Connection,
        effect_id: str,
        event_type: str,
        payload: Dict[str, Any],
    ) -> None:
        conn.execute(
            """
            INSERT INTO cash_flow_effect_events(
                effect_id, event_type, payload_json, created_at
            ) VALUES (?, ?, ?, ?)
            """,
            (
                effect_id,
                event_type,
                canonical_json(payload),
                bj_now_naive().isoformat(),
            ),
        )

    def append_event(
        self,
        effect_id: str,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._connect() as conn:
            self._append_event(conn, effect_id, event_type, payload or {})

    def get_effect(self, effect_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM cash_flow_effects WHERE effect_id = ?",
                (effect_id,),
            ).fetchone()
        return self._decode(row) if row else None

    def get_latest_for_record(
        self,
        record_id: str,
        *,
        effect_kind: str = "cash_flow",
    ) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM cash_flow_effects
                WHERE effect_kind = ? AND record_id = ?
                ORDER BY version DESC LIMIT 1
                """,
                (effect_kind, record_id),
            ).fetchone()
        return self._decode(row) if row else None

    @staticmethod
    def _is_managed_futu_posting_terminal(effect: Dict[str, Any]) -> bool:
        """Return True iff a record_only effect is a confirmed managed-Futu posting (not historical baseline)."""
        if effect.get("state") != "record_only":
            return False
        if effect.get("mode") != "apply":
            return False
        source = effect.get("source") or {}
        if source.get("deleted"):
            return False
        confirmation = effect.get("confirmation") or {}
        posting = confirmation.get("futu_posting")
        if not isinstance(posting, dict) or posting.get("deleted"):
            return False
        return bool(str(posting.get("reference") or "").strip())

    def get_previous_applied(self, effect_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            current = conn.execute(
                """
                SELECT effect_kind, record_id, version
                FROM cash_flow_effects WHERE effect_id = ?
                """,
                (effect_id,),
            ).fetchone()
            if not current:
                return None
            rows = conn.execute(
                """
                SELECT * FROM cash_flow_effects
                WHERE effect_kind = ? AND record_id = ? AND version < ?
                  AND state IN ('applied', 'record_only')
                ORDER BY version DESC
                """,
                (
                    current["effect_kind"],
                    current["record_id"],
                    current["version"],
                ),
            ).fetchall()
        for row in rows:
            decoded = self._decode(row)
            if decoded["state"] == "applied":
                return decoded
            if self._is_managed_futu_posting_terminal(decoded):
                return decoded
        return None

    def get_previous_version(self, effect: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM cash_flow_effects
                   WHERE effect_kind = ? AND record_id = ? AND version < ?
                   ORDER BY version DESC LIMIT 1""",
                (effect["effect_kind"], effect["record_id"], effect["version"]),
            ).fetchone()
        return self._decode(row) if row else None

    def inherit_audit_completion(
        self, *, parent: Dict[str, Any], source: Dict[str, Any],
        proof: Dict[str, Any], current: Optional[Dict[str, Any]] = None,
        plan_digest: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically retain completion evidence; never apply a financial effect.

        The application owns eligibility. Exact row comparisons fence stale
        decisions, including explicit recovery of an existing pending version.
        """
        if self.read_only:
            raise RuntimeError("read-only cash-flow effect store")
        scope = (
            nullcontext() if getattr(self._transaction_state, "connection", None)
            is not None else self.transaction()
        )
        with scope:
            if self.get_effect(parent["effect_id"]) != parent:
                raise RuntimeError("audit completion parent changed")
            latest = self.get_latest_for_record(parent["record_id"])
            if latest != (current or parent):
                raise RuntimeError("audit completion latest version changed")
            if current is None:
                current = self.create_version(
                    source=source,
                    source_hash=sha256_json({"contract": HASH_CONTRACT_VERSION, "source": source}),
                    state=parent["state"], mode=parent["mode"],
                    event_type="audit_timestamp_observed",
                )
            original = {key: current.get(key) for key in (
                "state", "confirmation", "preview_hash", "before", "targets",
                "target_source", "warnings", "last_error",
                "updated_at",
            )}
            confirmation = {
                **parent["confirmation"],
                "kind": "audit_timestamp_inherited",
                "parent_effect_id": parent["effect_id"],
                "completion_effect_id": proof["completion_effect_id"],
            }
            return self.update_effect(
                current["effect_id"], state=parent["state"],
                fields={
                    "confirmation_json": confirmation,
                    "preview_hash": parent["preview_hash"],
                    "before_json": parent.get("before"),
                    "targets_json": parent.get("targets"),
                    "target_source": parent.get("target_source"),
                    "warnings_json": parent.get("warnings"),
                    "last_error": None,
                },
                event_type="audit_timestamp_inherited",
                event_payload={**proof, "source_hash": current["source_hash"],
                               "plan_digest": plan_digest, "previous_fields": original},
                expected_states={current["state"]},
            )

    def list_effects(
        self,
        *,
        account: Optional[str] = None,
        latest_only: bool = True,
        states: Optional[Iterable[str]] = None,
    ) -> list[Dict[str, Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if account:
            conditions.append("e.account = ?")
            params.append(account)
        selected_states = tuple(states or ())
        if selected_states:
            conditions.append(f"e.state IN ({','.join('?' for _ in selected_states)})")
            params.extend(selected_states)
        if latest_only:
            conditions.append(
                """
                e.version = (
                    SELECT MAX(x.version) FROM cash_flow_effects x
                    WHERE x.effect_kind = e.effect_kind AND x.record_id = e.record_id
                )
                """
            )
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT e.* FROM cash_flow_effects e
                {where}
                ORDER BY e.flow_date, e.effect_kind, e.record_id, e.version
                """,
                params,
            ).fetchall()
        return [self._decode(row) for row in rows]

    def list_blockers(
        self,
        *,
        account: str,
        nav_date: str | date,
    ) -> list[Dict[str, Any]]:
        target_date = self._parse_date(nav_date)
        blockers = []
        for effect in self.list_effects(account=account, latest_only=True):
            state = str(effect["state"])
            if state in TERMINAL_STATES or state.startswith("superseded"):
                continue
            flow_date = self._parse_date(effect["flow_date"])
            if state == "scheduled" and target_date < flow_date:
                continue
            blockers.append(effect)
        return blockers

    def list_events(self, effect_id: str) -> list[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_id, event_type, payload_json, created_at
                FROM cash_flow_effect_events
                WHERE effect_id = ? ORDER BY event_id
                """,
                (effect_id,),
            ).fetchall()
        return [
            {
                "event_id": int(row["event_id"]),
                "event_type": row["event_type"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def begin_scan(self, *, scope: str) -> str:
        scan_run_id = f"cfs_{uuid.uuid4().hex}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cash_flow_scan_runs(
                    scan_run_id, scope, started_at, status
                ) VALUES (?, ?, ?, 'running')
                """,
                (scan_run_id, scope, bj_now_naive().isoformat()),
            )
        return scan_run_id

    def finish_scan(
        self,
        scan_run_id: str,
        *,
        status: str,
        source_record_count: Optional[int] = None,
        source_digest: Optional[str] = None,
        added_count: int = 0,
        changed_count: int = 0,
        deleted_count: int = 0,
        blocked_count: int = 0,
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        if status not in {"completed", "failed"}:
            raise ValueError("scan status must be completed or failed")
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE cash_flow_scan_runs
                SET completed_at = ?, status = ?, source_record_count = ?,
                    source_digest = ?, added_count = ?, changed_count = ?,
                    deleted_count = ?, blocked_count = ?, error = ?
                WHERE scan_run_id = ? AND status = 'running'
                """,
                (
                    bj_now_naive().isoformat(),
                    status,
                    source_record_count,
                    source_digest,
                    added_count,
                    changed_count,
                    deleted_count,
                    blocked_count,
                    error,
                    scan_run_id,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"scan run is not active: {scan_run_id}")
            row = conn.execute(
                "SELECT * FROM cash_flow_scan_runs WHERE scan_run_id = ?",
                (scan_run_id,),
            ).fetchone()
        return dict(row) if row else {}

    def latest_successful_scan(self, *, scope: Optional[str] = None) -> Optional[Dict[str, Any]]:
        condition = "AND scope = ?" if scope else ""
        params: tuple[Any, ...] = (scope,) if scope else ()
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM cash_flow_scan_runs
                WHERE status = 'completed' {condition}
                ORDER BY completed_at DESC LIMIT 1
                """,
                params,
            ).fetchone()
        return dict(row) if row else None

    def latest_scan(self, *, scope: Optional[str] = None) -> Optional[Dict[str, Any]]:
        condition = "WHERE scope = ?" if scope else ""
        params: tuple[Any, ...] = (scope,) if scope else ()
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM cash_flow_scan_runs
                {condition}
                ORDER BY started_at DESC LIMIT 1
                """,
                params,
            ).fetchone()
        return dict(row) if row else None

    def get_fingerprint(self, holding_identity: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM cash_holding_fingerprints
                WHERE holding_identity = ?
                """,
                (holding_identity,),
            ).fetchone()
        return dict(row) if row else None

    def list_fingerprints(self, *, account: Optional[str] = None) -> list[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM cash_holding_fingerprints
                ORDER BY holding_identity
                """
            ).fetchall()
        result = [dict(row) for row in rows]
        if account:
            result = [
                row for row in result
                if str(row["holding_identity"]).split("|", 2)[1] == account
            ]
        return result

    def observe_fingerprint(
        self,
        *,
        holding_identity: str,
        holding_record_id: Optional[str],
        amount: str,
        observation_hash: str,
    ) -> Dict[str, Any]:
        now = bj_now_naive().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cash_holding_fingerprints(
                    holding_identity, holding_record_id, last_observed_amount,
                    last_observed_hash, observed_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(holding_identity) DO UPDATE SET
                    holding_record_id = excluded.holding_record_id,
                    last_observed_amount = excluded.last_observed_amount,
                    last_observed_hash = excluded.last_observed_hash,
                    observed_at = excluded.observed_at,
                    updated_at = excluded.updated_at
                """,
                (
                    holding_identity,
                    holding_record_id,
                    amount,
                    observation_hash,
                    now,
                    now,
                ),
            )
        return self.get_fingerprint(holding_identity) or {}

    def confirm_fingerprint(
        self,
        *,
        holding_identity: str,
        holding_record_id: Optional[str],
        amount: str,
        confirmation_hash: str,
        effect_id: Optional[str],
    ) -> Dict[str, Any]:
        now = bj_now_naive().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cash_holding_fingerprints(
                    holding_identity, holding_record_id, last_confirmed_amount,
                    last_confirmed_hash, last_observed_amount,
                    last_observed_hash, confirmed_by_effect_id, observed_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(holding_identity) DO UPDATE SET
                    holding_record_id = excluded.holding_record_id,
                    last_confirmed_amount = excluded.last_confirmed_amount,
                    last_confirmed_hash = excluded.last_confirmed_hash,
                    last_observed_amount = excluded.last_observed_amount,
                    last_observed_hash = excluded.last_observed_hash,
                    confirmed_by_effect_id = excluded.confirmed_by_effect_id,
                    observed_at = excluded.observed_at,
                    updated_at = excluded.updated_at
                """,
                (
                    holding_identity,
                    holding_record_id,
                    amount,
                    confirmation_hash,
                    amount,
                    confirmation_hash,
                    effect_id,
                    now,
                    now,
                ),
            )
        return self.get_fingerprint(holding_identity) or {}

    def record_fx_confirmation(
        self,
        *,
        record_id: str,
        source_hash: str,
        exchange_rate: str,
        exchange_rate_date: str,
        exchange_rate_source: str,
        exchange_rate_evidence_type: str,
        cny_amount: str,
        confirmation: Dict[str, Any],
    ) -> str:
        confirmation_id = f"cfx_{uuid.uuid4().hex}"
        now = bj_now_naive().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cash_flow_fx_confirmations(
                    confirmation_id, record_id, source_hash, exchange_rate,
                    exchange_rate_date, exchange_rate_source,
                    exchange_rate_evidence_type, cny_amount,
                    confirmation_json, confirmed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    confirmation_id,
                    record_id,
                    source_hash,
                    exchange_rate,
                    exchange_rate_date,
                    exchange_rate_source,
                    exchange_rate_evidence_type,
                    cny_amount,
                    canonical_json(confirmation),
                    now,
                ),
            )
        return confirmation_id

    def latest_fx_confirmation(self, record_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM cash_flow_fx_confirmations
                WHERE record_id = ? ORDER BY confirmed_at DESC LIMIT 1
                """,
                (record_id,),
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["confirmation"] = json.loads(result.pop("confirmation_json"))
        return result

    def enqueue_receipt(
        self,
        *,
        receipt_key: str,
        receipt_type: str,
        payload: Dict[str, Any],
        effect_id: Optional[str] = None,
        scan_run_id: Optional[str] = None,
    ) -> bool:
        now = bj_now_naive().isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO cash_flow_effect_receipts(
                    receipt_key, receipt_type, effect_id, scan_run_id,
                    payload_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    receipt_key,
                    receipt_type,
                    effect_id,
                    scan_run_id,
                    canonical_json(payload),
                    now,
                    now,
                ),
            )
        return cursor.rowcount == 1

    def list_pending_receipts(self, *, limit: int = 100) -> list[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM cash_flow_effect_receipts
                WHERE status IN ('pending', 'failed')
                ORDER BY created_at LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def recover_interrupted_receipt_sends(self) -> list[str]:
        """Mark orphaned sends unknown while holding the dispatcher process lock."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            keys = [
                row[0] for row in conn.execute(
                    "SELECT receipt_key FROM cash_flow_effect_receipts WHERE status = 'sending'"
                )
            ]
            if not keys:
                return keys
            conn.execute(
                """
                UPDATE cash_flow_effect_receipts
                SET status = 'unknown', last_error = 'send interrupted', updated_at = ?
                WHERE status = 'sending'
                """,
                (bj_now_naive().isoformat(),),
            )
            return keys

    def start_receipt_send(self, receipt_key: str) -> None:
        """Persist the send boundary before invoking Feishu."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE cash_flow_effect_receipts SET status = 'sending', updated_at = ?
                WHERE receipt_key = ? AND status IN ('pending', 'failed')
                """,
                (bj_now_naive().isoformat(), receipt_key),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"receipt not available to send: {receipt_key}")

    def list_invalid_receipts(self, *, limit: int = 100) -> list[Dict[str, Any]]:
        """Return terminal render-contract failures for operator audit."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM cash_flow_effect_receipts
                WHERE status = 'invalid'
                ORDER BY updated_at DESC LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def mark_receipt(
        self,
        receipt_key: str,
        *,
        success: bool,
        retryable: bool = True,
        unknown: bool = False,
        message_id: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        status = "unknown" if unknown else "sent" if success else "failed" if retryable else "invalid"
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE cash_flow_effect_receipts
                SET status = ?, attempt_count = attempt_count + 1,
                    message_id = ?, last_error = ?, updated_at = ?
                WHERE receipt_key = ?
                """,
                (
                    status,
                    message_id,
                    error,
                    bj_now_naive().isoformat(),
                    receipt_key,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"receipt not found: {receipt_key}")

    @staticmethod
    def _decode(row: sqlite3.Row) -> Dict[str, Any]:
        result = dict(row)
        for column, output_key in JSON_COLUMNS.items():
            raw = result.pop(column, None)
            result[output_key] = json.loads(raw) if raw else None
        return result
