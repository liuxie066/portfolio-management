"""SQLite connection lifecycle, locking, and bounded Decimal domain validation."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import os
import json
import math
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator, Optional

from src.domain.holding_values import canonical_holding_number
from src.models import AssetType, FUTU_PENDING_ASSET_ID, DATETIME_FORMAT
from src.process_lock import host_quiesce_shared, resolve_quiesce_data_dir
from src.time_utils import remaining_timeout


MAX_QUANTITY_ABS = Decimal("1000000000000")  # 10^12
MAX_QUANTITY_SCALE = 12
MAX_PRICE_OR_COST = Decimal("1000000000")  # 10^9
MAX_PRICE_OR_COST_SCALE = 8
MAX_CONTRACT_MULTIPLIER = 1_000_000  # 10^6
MAX_CASH_AMOUNT_ABS = Decimal("1000000000000")  # 10^12
MAX_CASH_SCALE = 2

_LOCK_REGISTRY_GUARD = threading.Lock()
_PATH_RLOCKS: dict[str, threading.RLock] = {}
_TX_THREAD_STATE = threading.local()


def _rlock_for_path(resolved_path: str) -> threading.RLock:
    with _LOCK_REGISTRY_GUARD:
        lock = _PATH_RLOCKS.get(resolved_path)
        if lock is None:
            lock = threading.RLock()
            _PATH_RLOCKS[resolved_path] = lock
        return lock


def _active_write_paths() -> set[str]:
    paths = getattr(_TX_THREAD_STATE, "write_paths", None)
    if paths is None:
        paths = set()
        _TX_THREAD_STATE.write_paths = paths
    return paths


class NumericDomainError(ValueError):
    """Raised when a financial number violates the bounded Decimal input domain."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "NUMERIC_PRECISION_EXCEEDED",
        field: str = "",
        status_code: int = 422,
    ) -> None:
        self.code = code
        self.field = field
        self.status_code = status_code
        super().__init__(f"{code}: {message}")


def utc_now_iso() -> str:
    """Return canonical UTC RFC3339 timestamp with trailing 'Z'."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def parse_strict_decimal(value: Any, *, field_name: str) -> Decimal:
    """Parse a finite Decimal without silently accepting booleans or garbage."""
    if value is None or isinstance(value, bool):
        raise NumericDomainError(
            f"{field_name} must be a finite decimal number, got {value!r}",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    if isinstance(value, Decimal):
        parsed = value
    else:
        text = str(value).replace(",", "").strip()
        if not text:
            raise NumericDomainError(
                f"{field_name} must be a non-empty decimal number",
                code="NUMERIC_PRECISION_EXCEEDED",
                field=field_name,
            )
        try:
            parsed = Decimal(text)
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise NumericDomainError(
                f"{field_name} is not a valid decimal number: {value!r}",
                code="NUMERIC_PRECISION_EXCEEDED",
                field=field_name,
            ) from exc
    if not parsed.is_finite():
        raise NumericDomainError(
            f"{field_name} must be finite: {value!r}",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    return parsed


def decimal_scale(value: Decimal) -> int:
    """Return the exact number of significant fractional decimal digits without context rounding."""
    dec_tuple = value.as_tuple()
    exponent = dec_tuple.exponent
    if not isinstance(exponent, int):
        raise NumericDomainError(
            f"non-finite decimal value: {value!r}",
            code="NUMERIC_PRECISION_EXCEEDED",
        )
    if exponent >= 0:
        return 0
    digits = dec_tuple.digits
    trailing_zeros = 0
    for digit in reversed(digits):
        if digit == 0:
            trailing_zeros += 1
        else:
            break
    if trailing_zeros == len(digits):
        return 0
    return max(0, -exponent - trailing_zeros)


def is_cash_like_holding(asset_id: Any, asset_type: Any) -> bool:
    """Identify cash, MMF, and pending transit holdings bound to 0.01 precision."""
    if isinstance(asset_type, AssetType):
        if asset_type in {AssetType.CASH, AssetType.MMF}:
            return True
    elif isinstance(asset_type, str) and asset_type.strip().lower() in {"cash", "mmf"}:
        return True
    normalized_id = str(asset_id or "").strip().upper()
    return (
        normalized_id == FUTU_PENDING_ASSET_ID
        or normalized_id.endswith("-CASH")
        or normalized_id.endswith("-MMF")
    )


def validate_holding_quantity(
    value: Any,
    *,
    is_cash_like: bool = False,
    field_name: str = "quantity",
) -> Decimal:
    """Validate holding quantity against the bounded Decimal domain."""
    parsed = parse_strict_decimal(value, field_name=field_name)
    if parsed.copy_abs() >= MAX_QUANTITY_ABS:
        raise NumericDomainError(
            f"{field_name} magnitude must be < 10^12, got {canonical_holding_number(parsed)}",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    scale = decimal_scale(parsed)
    if is_cash_like:
        if scale > MAX_CASH_SCALE:
            raise NumericDomainError(
                f"{field_name} for cash/MMF/pending asset allows at most {MAX_CASH_SCALE} "
                f"decimal places, got {canonical_holding_number(parsed)}",
                code="CASH_PRECISION_EXCEEDED",
                field=field_name,
            )
    elif scale > MAX_QUANTITY_SCALE:
        raise NumericDomainError(
            f"{field_name} allows at most {MAX_QUANTITY_SCALE} decimal places, "
            f"got {canonical_holding_number(parsed)}",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    return parsed


def validate_price_or_cost(
    value: Any,
    *,
    field_name: str = "avg_cost",
    allow_zero: bool = True,
) -> Decimal:
    """Validate unit price or average cost against 0 <= v < 10^9 and scale <= 8."""
    parsed = parse_strict_decimal(value, field_name=field_name)
    if parsed < 0 or (not allow_zero and parsed == 0) or parsed >= MAX_PRICE_OR_COST:
        raise NumericDomainError(
            f"{field_name} must satisfy {'0 <= v < 10^9' if allow_zero else '0 < v < 10^9'}, "
            f"got {canonical_holding_number(parsed)}",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    scale = decimal_scale(parsed)
    if scale > MAX_PRICE_OR_COST_SCALE:
        raise NumericDomainError(
            f"{field_name} allows at most {MAX_PRICE_OR_COST_SCALE} decimal places, "
            f"got {canonical_holding_number(parsed)}",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    return parsed


def validate_contract_multiplier(
    value: Any,
    *,
    field_name: str = "contract_multiplier",
) -> int:
    """Validate contract multiplier as positive integer in [1, 10^6]."""
    if isinstance(value, bool) or value is None:
        raise NumericDomainError(
            f"{field_name} must be an integer in [1, {MAX_CONTRACT_MULTIPLIER}]",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    parsed = parse_strict_decimal(value, field_name=field_name)
    if decimal_scale(parsed) > 0:
        raise NumericDomainError(
            f"{field_name} must be a positive integer, got {canonical_holding_number(parsed)}",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    if parsed < 1 or parsed > MAX_CONTRACT_MULTIPLIER:
        raise NumericDomainError(
            f"{field_name} must be in [1, {MAX_CONTRACT_MULTIPLIER}], got {canonical_holding_number(parsed)}",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    return int(parsed)


def validate_cash_amount(
    value: Any,
    *,
    field_name: str = "amount",
) -> Decimal:
    """Validate cash/cash_flow monetary amount against |v| < 10^12 and scale <= 2."""
    parsed = parse_strict_decimal(value, field_name=field_name)
    if parsed.copy_abs() >= MAX_CASH_AMOUNT_ABS:
        raise NumericDomainError(
            f"{field_name} magnitude must be < 10^12, got {canonical_holding_number(parsed)}",
            code="NUMERIC_PRECISION_EXCEEDED",
            field=field_name,
        )
    if decimal_scale(parsed) > MAX_CASH_SCALE:
        raise NumericDomainError(
            f"{field_name} allows at most {MAX_CASH_SCALE} decimal places, "
            f"got {canonical_holding_number(parsed)}",
            code="CASH_PRECISION_EXCEEDED",
            field=field_name,
        )
    return parsed


def canonical_decimal_text(value: Any, *, field_name: str = "number") -> str:
    """Convert any finite number to canonical Decimal TEXT without float rounding."""
    return canonical_holding_number(parse_strict_decimal(value, field_name=field_name))


class SqliteConnectionManager:
    """Short-lived SQLite connection manager with explicit close and lock ordering.

    Lock order enforced on every write transaction:
        1. ``host-quiesce.lock`` (LOCK_SH)
        2. Per-DB in-process ``threading.RLock``
        3. ``BEGIN IMMEDIATE`` SQLite write transaction

    Every connection is explicitly closed in ``finally`` to prevent FD leaks.
    """

    def __init__(
        self,
        db_path: Path | str,
        *,
        data_dir: Optional[Path | str] = None,
        busy_timeout_ms: int = 10000,
    ) -> None:
        self.db_path = Path(db_path).expanduser()
        self._explicit_data_dir = Path(data_dir).expanduser() if data_dir is not None else None
        self.busy_timeout_ms = int(busy_timeout_ms)

    @property
    def resolved_db_path(self) -> Path:
        return self.db_path.resolve()

    @property
    def quiesce_data_dir(self) -> Path:
        return resolve_quiesce_data_dir(
            self.db_path.parent,
            data_dir=self._explicit_data_dir,
        )

    def _configure_write_pragmas(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        conn.execute("PRAGMA temp_store = MEMORY")

    @contextmanager
    def read_connection(
        self,
        *,
        deadline: float | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Open a short-lived read-only SQLite connection and close it in finally."""
        remaining_timeout(deadline, float("inf"))
        resolved = self.resolved_db_path
        if not resolved.exists():
            raise FileNotFoundError(f"SQLite primary database does not exist: {resolved}")
        uri = f"{resolved.as_uri()}?mode=ro"
        timeout_sec = max(0.1, self.busy_timeout_ms / 1000.0)
        if deadline is not None:
            rem = remaining_timeout(deadline, timeout_sec)
            timeout_sec = max(0.05, min(timeout_sec, rem))
        conn = sqlite3.connect(uri, uri=True, timeout=timeout_sec, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute(f"PRAGMA busy_timeout = {int(timeout_sec * 1000)}")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute one atomic BEGIN IMMEDIATE write transaction under host quiesce."""
        resolved_key = str(self.resolved_db_path)
        active_paths = _active_write_paths()
        if resolved_key in active_paths:
            raise RuntimeError(
                f"nested SQLite write transactions are not supported: {resolved_key}"
            )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        existed = self.db_path.exists()
        rlock = _rlock_for_path(resolved_key)
        with host_quiesce_shared(data_dir=self.quiesce_data_dir), rlock:
            conn = sqlite3.connect(
                self.db_path,
                timeout=max(0.1, self.busy_timeout_ms / 1000.0),
                isolation_level=None,
            )
            active_paths.add(resolved_key)
            try:
                conn.row_factory = sqlite3.Row
                self._configure_write_pragmas(conn)
                if not existed and self.db_path.exists():
                    os.chmod(self.db_path, 0o600)
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                active_paths.discard(resolved_key)
                conn.close()


def encode_source_timestamp(value: Any) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Encode source audit facts without collapsing their JSON type or milliseconds."""
    if value is None:
        return None, None, None
    if isinstance(value, bool):
        raise ValueError("invalid timestamp value")
    zone = timezone(timedelta(hours=8))
    if isinstance(value, (int, float)) or (
        isinstance(value, Decimal) and type(value).__name__ == "_JsonFloatDecimal"
    ):
        try:
            numeric = float(value)
            if not math.isfinite(numeric):
                raise ValueError("invalid timestamp value")
            seconds = numeric / 1000 if abs(numeric) >= 100_000_000_000 else numeric
            text = datetime.fromtimestamp(seconds, tz=zone).strftime(DATETIME_FORMAT)
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError("invalid timestamp value") from exc
        raw = json.dumps(value if isinstance(value, int) else numeric, allow_nan=False)
        return text, raw, None
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("invalid timestamp value")
        rendered = format(value, "f")
    elif isinstance(value, datetime):
        local = value.astimezone(zone).replace(tzinfo=None) if value.tzinfo else value
        rendered = local.strftime(DATETIME_FORMAT)
    elif isinstance(value, date):
        rendered = value.isoformat()
    elif isinstance(value, str):
        if value == "":
            return None, None, "empty_string->NULL"
        rendered = value
    else:
        raise ValueError("invalid timestamp value")
    return rendered, json.dumps(rendered, ensure_ascii=False), None


def decode_source_timestamp(row: sqlite3.Row, *, raw_col: str, text_col: str) -> Any:
    """Read v2 raw JSON, retaining the legacy fallback for v1 and upgraded rows."""
    if raw_col in row.keys() and row[raw_col] is not None:
        return json.loads(row[raw_col])
    return row[text_col]


def _table_has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row["name"] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def sync_holding_source_timestamps(
    conn: sqlite3.Connection, record_id: str, updated_at: str, *, created: bool = False,
) -> None:
    """Keep raw audit facts current inside a holding write, safely skipping v1."""
    if not _table_has_column(conn, "holdings", "legacy_updated_at_raw_json"):
        return
    raw = encode_source_timestamp(updated_at)[1]
    if created:
        conn.execute(
            "UPDATE holdings SET legacy_created_at_raw_json = ?, legacy_updated_at_raw_json = ? WHERE record_id = ?",
            (raw, raw, record_id),
        )
    else:
        conn.execute("UPDATE holdings SET legacy_updated_at_raw_json = ? WHERE record_id = ?", (raw, record_id))
