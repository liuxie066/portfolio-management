"""Fx Confirmation operations mixin for OperationStateStore."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any
from typing import Dict
from typing import Optional
from pathlib import Path
import json
import sqlite3

from src.app.cash_flow_fx_confirmation import evaluate_cash_flow_fx_confirmation
from src.process_lock import host_quiesce_shared
from .._json import canonical_json as _canonical_json


class FXConfirmationConflictError(RuntimeError):
    """Raised when an existing FX confirmation conflicts with incoming evidence."""

    def __init__(
        self,
        message: str,
        *,
        record_id: str,
        existing_confirmation: Optional[Dict[str, Any]] = None,
        code: str = "FX_CONFIRMATION_CONFLICT",
        status_code: int = 409,
    ) -> None:
        self.code = code
        self.status_code = int(status_code)
        self.record_id = record_id
        self.existing_confirmation = existing_confirmation
        super().__init__(f"{code}: {message}")


def _decimal_equal(left: Any, right: Any) -> bool:
    try:
        a = Decimal(str(left).strip())
        b = Decimal(str(right).strip())
        return a.is_finite() and b.is_finite() and a == b
    except (InvalidOperation, AttributeError, TypeError, ValueError):
        return False


def _fx_confirmation_exact_match(
    row: Dict[str, Any],
    existing: Dict[str, Any],
    *,
    source_hash: str,
    exchange_rate: str,
    exchange_rate_date: str,
    exchange_rate_source: str,
    exchange_rate_evidence_type: str,
    cny_amount: str,
) -> bool:
    evaluation = evaluate_cash_flow_fx_confirmation(row, existing)
    return (
        bool(evaluation.get("valid"))
        and str(existing.get("source_hash") or "") == str(source_hash)
        and _decimal_equal(existing.get("exchange_rate"), exchange_rate)
        and _decimal_equal(existing.get("cny_amount"), cny_amount)
        and str(existing.get("exchange_rate_date") or "") == str(exchange_rate_date)
        and str(existing.get("exchange_rate_source") or "") == str(exchange_rate_source)
        and str(existing.get("exchange_rate_evidence_type") or "")
        == str(exchange_rate_evidence_type)
    )


class FxConfirmationMixin:
    def check_fx_confirmation_compatible(
        self,
        *,
        record_id: str,
        row: Dict[str, Any],
        source_hash: str,
        exchange_rate: str,
        exchange_rate_date: str,
        exchange_rate_source: str,
        exchange_rate_evidence_type: str,
        cny_amount: str,
    ) -> Optional[Dict[str, Any]]:
        """Read-only preflight: return None if absent, existing dict if exact match, else raise conflict."""
        existing = self.latest_fx_confirmation(record_id)
        if existing is None:
            return None
        if _fx_confirmation_exact_match(
            row,
            existing,
            source_hash=source_hash,
            exchange_rate=exchange_rate,
            exchange_rate_date=exchange_rate_date,
            exchange_rate_source=exchange_rate_source,
            exchange_rate_evidence_type=exchange_rate_evidence_type,
            cny_amount=cny_amount,
        ):
            return existing
        raise FXConfirmationConflictError(
            f"existing FX confirmation {existing.get('confirmation_id')} conflicts with "
            f"incoming evidence for record_id={record_id}",
            record_id=record_id,
            existing_confirmation=existing,
        )

    def record_fx_confirmation(
        self,
        *,
        confirmation_id: str,
        record_id: str,
        source_hash: str,
        exchange_rate: str,
        exchange_rate_date: str,
        exchange_rate_source: str,
        exchange_rate_evidence_type: str,
        cny_amount: str,
        confirmation: Dict[str, Any],
    ) -> str:
        now = self.now_factory().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO cash_flow_fx_confirmations(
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
                    _canonical_json(confirmation),
                    now,
                ),
            )
        return confirmation_id

    def record_fx_confirmation_if_absent_or_matching(
        self,
        *,
        confirmation_id: str,
        record_id: str,
        row: Dict[str, Any],
        source_hash: str,
        exchange_rate: str,
        exchange_rate_date: str,
        exchange_rate_source: str,
        exchange_rate_evidence_type: str,
        cny_amount: str,
        confirmation: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Atomically record FX confirmation in one BEGIN IMMEDIATE tx or verify exact match.

        Prevents cross-process races between Step B and manual ``fx-confirm`` /
        ``reconcile``:
        - No existing confirmation -> inserts and commits.
        - Existing latest confirmation is valid for ``row`` AND matches all
          evidence fields -> idempotent no-write return.
        - Existing latest confirmation differs OR is stale/invalid for ``row`` ->
          raises ``FXConfirmationConflictError`` with zero writes.
        """
        if self.read_only:
            raise RuntimeError("cannot write FX confirmation on read-only OperationStateStore")
        now = self.now_factory().isoformat()
        with host_quiesce_shared(data_dir=self._quiesce_data_dir()):
            conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout = 10000")
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("BEGIN IMMEDIATE")
                existing_row = conn.execute(
                    """
                    SELECT * FROM cash_flow_fx_confirmations
                    WHERE record_id = ?
                    ORDER BY confirmed_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (record_id,),
                ).fetchone()
                if existing_row is not None:
                    existing = dict(existing_row)
                    existing["confirmation"] = json.loads(existing.pop("confirmation_json"))
                    exact_match = _fx_confirmation_exact_match(
                        row,
                        existing,
                        source_hash=source_hash,
                        exchange_rate=exchange_rate,
                        exchange_rate_date=exchange_rate_date,
                        exchange_rate_source=exchange_rate_source,
                        exchange_rate_evidence_type=exchange_rate_evidence_type,
                        cny_amount=cny_amount,
                    )
                    conn.execute("ROLLBACK")
                    if exact_match:
                        return {
                            "status": "matched_existing",
                            "confirmation_id": str(existing["confirmation_id"]),
                            "idempotent_replay": True,
                        }
                    raise FXConfirmationConflictError(
                        f"existing FX confirmation {existing.get('confirmation_id')} conflicts with "
                        f"incoming evidence for record_id={record_id}",
                        record_id=record_id,
                        existing_confirmation=existing,
                    )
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
                        _canonical_json(confirmation),
                        now,
                    ),
                )
                conn.execute("COMMIT")
                return {
                    "status": "recorded",
                    "confirmation_id": confirmation_id,
                    "idempotent_replay": False,
                }
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def latest_fx_confirmation(self, record_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM cash_flow_fx_confirmations
                WHERE record_id = ? ORDER BY confirmed_at DESC, rowid DESC LIMIT 1
                """,
                (record_id,),
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["confirmation"] = json.loads(result.pop("confirmation_json"))
        return result

    def import_legacy_fx_confirmations(
        self,
        legacy_db_path: str | Path,
    ) -> Dict[str, int]:
        """Idempotently import confirmations from an initialized effects DB."""
        legacy_path = Path(legacy_db_path).expanduser()
        if not legacy_path.exists():
            raise FileNotFoundError(f"legacy effect database not found: {legacy_path}")
        source = sqlite3.connect(
            f"file:{legacy_path}?mode=ro",
            uri=True,
            timeout=10,
        )
        source.row_factory = sqlite3.Row
        try:
            table = source.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'cash_flow_fx_confirmations'
                """
            ).fetchone()
            if not table:
                return {"scanned": 0, "imported": 0}
            rows = source.execute(
                "SELECT * FROM cash_flow_fx_confirmations"
            ).fetchall()
        finally:
            source.close()

        imported = 0
        with self._connect() as conn:
            for row in rows:
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO cash_flow_fx_confirmations(
                        confirmation_id, record_id, source_hash, exchange_rate,
                        exchange_rate_date, exchange_rate_source,
                        exchange_rate_evidence_type, cny_amount,
                        confirmation_json, confirmed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    tuple(row[key] for key in (
                        "confirmation_id",
                        "record_id",
                        "source_hash",
                        "exchange_rate",
                        "exchange_rate_date",
                        "exchange_rate_source",
                        "exchange_rate_evidence_type",
                        "cny_amount",
                        "confirmation_json",
                        "confirmed_at",
                    )),
                )
                imported += int(cursor.rowcount == 1)
        return {"scanned": len(rows), "imported": imported}

    def import_default_legacy_fx_confirmations(self) -> Dict[str, int]:
        """Carry forward the previous default FX authority during NAV preflight."""
        if self.db_path != self.resolve_db_path():
            return {"scanned": 0, "imported": 0}
        from src.app.cash_flow_effect_store import CashFlowEffectStore

        legacy_path = CashFlowEffectStore.resolve_db_path()
        if legacy_path == self.db_path or not legacy_path.exists():
            return {"scanned": 0, "imported": 0}
        return self.import_legacy_fx_confirmations(legacy_path)
