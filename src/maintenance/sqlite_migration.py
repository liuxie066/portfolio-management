"""Feishu -> SQLite offline migration, L1/L2 parity, T0 dual-baseline verification, and T1 diff-baseline.

Implements v7 PR-3 boundaries:
- Phase 0: ``audit_feishu_for_migration`` (static isolated export + strict blocker audit)
- Phase 1: ``import_feishu_to_sqlite`` (atomic single-tx lossless import with write_seq='0')
           + ``run_shadow_workflow_parity`` (same-starting-point dual-backend scan & FX check)
- Phase 2: ``verify_l1_data_parity`` & ``verify_l2_parity`` (all 13 OM V1 HTTP routes +
           dual-scenario dry-run daily-job including non-skipped calculable NAV day)
- Phase 3: ``check_effects_scan_lag`` (fail-closed pre-seal lag check),
           ``prepare_cutover_baseline`` (pre-sampling RO check -> close all live conns ->
           separate recovery_set & live_target_snapshot sampling -> isolated T0 rehearsal ->
           pure-filesystem pre-unfreeze verification under continuous host-quiesce LOCK_EX)
- Phase 4: ``diff_baseline`` (fail-closed immutable recovery-set verification + 3-DB row-level
           diff across explicit PK tables & summary tables for T1 troubleshooting only)
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
import copy
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence
import unicodedata

from src import config
from src.app.nav_account_scope import nav_accounts, resolve_nav_accounts
from src.app.business_calendar_service import BusinessCalendarService
from src.app.cash_flow_effect_service import CashFlowEffectService
from src.app.cash_flow_effect_store import (
    CashFlowEffectStore,
    UNRESOLVED_STATES,
    verify_effect_source_digest,
    verify_effects_schema_readonly,
)
from src.app.cash_flow_fx_confirmation import evaluate_cash_flow_fx_confirmation
from src.app.compensation_service import CompensationService
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.nav_valuation_evidence_service import NavValuationEvidenceStore
from src.app.operation_state._schema import verify_operation_state_schema_readonly
from src.app.operation_state_store import OperationStateStore
from src.domain.cash_flow_contracts import (
    CASH_FLOW_CANONICAL_FIELDS,
    CASH_FLOW_MONEY_QUANT,
    CASH_FLOW_TYPES,
    CashFlowManualDatasetAudit,
    CompletedCashFlowFacts,
    ManualCashFlowFacts,
    RawCashFlowRecord,
    cash_flow_generated_fingerprint,
)
from src.domain.holding_currencies import is_known_holding_currency
from src.domain.holding_values import canonical_holding_number, holding_broker_scope
from src.models import (
    AssetClass,
    AssetType,
    Industry,
)
from src.process_lock import host_quiesce_exclusive, validate_quiesce_timeout
from src.storage.sqlite.backup import (
    KNOWN_EFFECT_KINDS,
    MANIFEST_VERSION,
    REQUIRED_RECOVERY_DBS,
    RecoveryVerificationError,
    _is_sha256_hex,
    _open_readonly,
    _sha256_file,
    _sqlite_backup_file,
    _validate_manifest_and_files,
    _verify_sqlite_pragmas,
    backup_consistent_recovery,
)
from src.storage.sqlite.connection import (
    encode_source_timestamp,
    NumericDomainError,
    SqliteConnectionManager,
    canonical_decimal_text,
    decimal_scale,
    is_cash_like_holding,
    utc_now_iso,
    validate_cash_amount,
    validate_contract_multiplier,
    validate_holding_quantity,
    validate_price_or_cost,
)
from src.storage.sqlite.migrations import apply_migrations, verify_schema_readonly
from src.storage.sqlite.repositories.cash_flow import (
    _PENDING_IMPORT_RAW_META_KEY,
    pending_cash_flow_row_fingerprint,
)
from src.storage.sqlite.storage import SqliteStorage
from src.time_utils import bj_today


BEIJING_TZ = timezone(timedelta(hours=8))
RECORD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
ACCOUNT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CORE_FEISHU_TABLES: tuple[str, ...] = (
    "holdings",
    "cash_flow",
    "nav_history",
    "holdings_snapshot",
)
OPTIONAL_FEISHU_TABLES: tuple[str, ...] = ("transactions",)
ALL_FEISHU_TABLES: tuple[str, ...] = CORE_FEISHU_TABLES + OPTIONAL_FEISHU_TABLES

EXPORT_MANIFEST_VERSION = "pm.feishu_export.v1"
CUTOVER_BASELINE_VERSION = "pm.cutover_baseline.v1"
SHADOW_BINDING_VERSION = "pm.shadow_effects_binding.v1"
_PLAIN_DECIMAL_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_GROUPED_DECIMAL_RE = re.compile(r"^[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?$")

LIVE_TARGET_TRACKED_FILES: tuple[str, ...] = (
    "portfolio.sqlite3",
    "portfolio.sqlite3-wal",
    "portfolio.sqlite3-shm",
    "cash_flow_effects.sqlite3",
    "cash_flow_effects.sqlite3-wal",
    "cash_flow_effects.sqlite3-shm",
    "pm_operation_state.sqlite3",
    "pm_operation_state.sqlite3-wal",
    "pm_operation_state.sqlite3-shm",
    "compensation_tasks.jsonl",
)

# Explicit diff-baseline table specs (v7 §6.6(2))
PORTFOLIO_ROW_DIFF_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("accounts", ("account_id",)),
    ("account_groups", ("group_id",)),
    ("account_group_members", ("group_id", "account_id")),
    ("holdings", ("record_id",)),
    ("cash_flow", ("record_id",)),
    ("nav_history", ("record_id",)),
    ("holdings_snapshot", ("record_id",)),
    ("holding_audit_log", ("audit_id",)),
    ("effect_apply_receipts", ("effect_id",)),
    ("transactions_archive", ("record_id",)),
)
PORTFOLIO_SUMMARY_TABLES: tuple[str, ...] = (
    "db_meta",
    "schema_migrations",
)

EFFECTS_ROW_DIFF_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cash_flow_effects", ("effect_id",)),
    ("cash_holding_fingerprints", ("holding_identity",)),
    ("cash_flow_effect_events", ("event_id",)),
    ("cash_flow_effect_receipts", ("receipt_key",)),
)
EFFECTS_SUMMARY_TABLES: tuple[str, ...] = (
    "effect_meta",
    "cash_flow_scan_runs",
    "cash_flow_fx_confirmations",
)

OPERATION_ROW_DIFF_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cash_flow_fx_confirmations", ("confirmation_id",)),
    ("futu_refresh_inbox", ("account", "request_id")),
    ("nav_receipt_outbox", ("receipt_key",)),
    ("operation_receipt_outbox", ("receipt_key",)),
)
OPERATION_SUMMARY_TABLES: tuple[str, ...] = (
    "futu_mmf_transfer_observations",
    "futu_mmf_settlement_flows",
    "holding_reconciliation_cases",
    "holding_reconciliation_events",
    "holding_event_inbox",
    "cash_flow_event_inbox",
    "agent_name_operations",
    "operation_meta",
    "holding_change_monitor",
    "holding_change_observations",
)

_NAV_NUMERIC_COLUMNS: tuple[str, ...] = (
    "total_value",
    "shares",
    "nav",
    "cash_value",
    "stock_value",
    "fund_value",
    "cn_stock_value",
    "us_stock_value",
    "hk_stock_value",
    "stock_weight",
    "cash_weight",
    "cash_flow",
    "share_change",
    "mtd_nav_change",
    "ytd_nav_change",
    "pnl",
    "mtd_pnl",
    "ytd_pnl",
)

_VALID_ASSET_TYPES = frozenset(item.value for item in AssetType)
_VALID_ASSET_CLASSES = frozenset(item.value for item in AssetClass)
_VALID_INDUSTRIES = frozenset(item.value for item in Industry)
_VALID_CASH_FLOW_CURRENCIES = frozenset({"CNY", "USD", "HKD"})


class MigrationError(RuntimeError):
    """Fail-closed migration, parity, cutover, or baseline verification error."""

    def __init__(self, message: str, *, code: str, details: Optional[Dict[str, Any]] = None) -> None:
        self.code = code
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _sha256_canonical(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


class _JsonFloatDecimal(Decimal):
    """Decimal subclass marking values decoded directly from JSON floating-point literals."""


def _preserve_pending_raw_field_value(value: Any) -> Any:
    """Preserve exact JSON-compatible Feishu raw value for pending cash_flow effect hashing."""
    if isinstance(value, _JsonFloatDecimal):
        return float(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _exclusive_publish_file(staging_path: Path, target_path: Path, *, conflict_code: str = "TARGET_ALREADY_EXISTS") -> None:
    """Atomically publish staging_path to target_path without ever overwriting an existing path."""
    try:
        os.link(staging_path, target_path)
    except FileExistsError as exc:
        raise MigrationError(
            f"target path already exists (refusing overwrite): {target_path}",
            code=conflict_code,
        ) from exc
    staging_path.unlink(missing_ok=True)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, _JsonFloatDecimal):
        # Keep exact JSON Number when IEEE-754 float is lossless (e.g. cash_flow amounts),
        # and serialize high-precision values as exact canonical strings to prevent float loss.
        try:
            as_float = float(value)
            if Decimal(str(as_float)) == value:
                return as_float
        except (OverflowError, ValueError, InvalidOperation):
            pass
        return canonical_holding_number(value)
    if isinstance(value, Decimal):
        return canonical_holding_number(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _parse_feishu_decimal(
    value: Any,
    *,
    field_name: str,
    allow_thousands_commas: bool = False,
) -> Decimal:
    """Parse a Feishu raw numeric field directly to exact Decimal without float rounding.

    Rejects ambiguous or malformed formatting (e.g. misplaced commas like ``'-5,00'``,
    internal spaces like ``'1 2'``, underscores like ``'1_000'``, currency symbols,
    or accounting parentheses) fail-closed.
    """
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite decimal number, got {value!r}")
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, int):
        parsed = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite, got {value!r}")
        parsed = Decimal(str(value))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError(f"{field_name} is blank")
        if _PLAIN_DECIMAL_RE.fullmatch(raw):
            cleaned = raw
        elif allow_thousands_commas and _GROUPED_DECIMAL_RE.fullmatch(raw):
            cleaned = raw.replace(",", "")
        else:
            raise ValueError(f"{field_name} has invalid decimal format: {value!r}")
        try:
            parsed = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} is not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"{field_name} has unsupported numeric type: {type(value).__name__}")
    if not parsed.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return parsed


def _parse_optional_decimal(
    value: Any,
    *,
    field_name: str,
    allow_thousands_commas: bool = False,
) -> Optional[Decimal]:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return _parse_feishu_decimal(
        value,
        field_name=field_name,
        allow_thousands_commas=allow_thousands_commas,
    )


def _has_trailing_zero_difference(
    raw_value: Any,
    canonical_text: str,
    *,
    allow_thousands_commas: bool = False,
) -> bool:
    if not isinstance(raw_value, str):
        return False
    stripped = raw_value.strip()
    if not stripped or stripped == canonical_text:
        return False
    try:
        dec = _parse_feishu_decimal(
            stripped,
            field_name="number",
            allow_thousands_commas=allow_thousands_commas,
        )
    except ValueError:
        return False
    normalized_raw = stripped.replace(",", "") if allow_thousands_commas else stripped
    return canonical_holding_number(dec) == canonical_text and normalized_raw != canonical_text


def _parse_feishu_iso_date(value: Any, *, field_name: str) -> str:
    """Parse Feishu date (ms timestamp, date/datetime, ISO/slash string) to strict YYYY-MM-DD."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field_name} is required")
    if isinstance(value, datetime):
        resolved = value.astimezone(BEIJING_TZ).date() if value.tzinfo else value.date()
        return resolved.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float, Decimal)):
        try:
            dt = datetime.fromtimestamp(float(value) / 1000.0, tz=BEIJING_TZ)
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError(f"invalid {field_name} timestamp: {value!r}") from exc
        return dt.date().isoformat()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field_name} is blank")
        if ISO_DATE_RE.fullmatch(text):
            return date.fromisoformat(text).isoformat()
        if re.fullmatch(r"\d{4}/\d{2}/\d{2}", text):
            return datetime.strptime(text, "%Y/%m/%d").date().isoformat()
        try:
            parsed_dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid {field_name}: {value!r}") from exc
        resolved = parsed_dt.astimezone(BEIJING_TZ).date() if parsed_dt.tzinfo else parsed_dt.date()
        return resolved.isoformat()
    raise ValueError(f"unsupported {field_name} type: {type(value).__name__}")


def _normalize_broker_nfkc_key(raw_broker: str) -> str:
    nfkc = unicodedata.normalize("NFKC", raw_broker)
    folded = "".join(ch for ch in nfkc if not ch.isspace())
    folded = folded.replace("（", "(").replace("）", ")")
    return folded.casefold()


def _broker_semantic_family(raw_broker: str) -> str:
    nfkc = unicodedata.normalize("NFKC", raw_broker)
    return holding_broker_scope(nfkc)


def _reject_nonfinite_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant is not allowed: {token!r}")


def _exact_json_canonical_text(value: Any) -> str:
    """Render a JSON value canonically with sorted keys and exact Decimal numbers (zero float loss).

    Preserves exact JSON value types: numbers are emitted unquoted (never converted to strings),
    booleans stay ``true``/``false`` (distinct from ``1``/``0``), strings stay JSON-quoted.
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"non-finite Decimal in JSON: {value!r}")
        return canonical_holding_number(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite float in JSON: {value!r}")
        return canonical_holding_number(Decimal(str(value)))
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_exact_json_canonical_text(item) for item in value) + "]"
    if isinstance(value, Mapping):
        parts: List[str] = []
        for key in sorted(value.keys(), key=str):
            if not isinstance(key, str):
                raise ValueError(f"JSON object keys must be strings, got {type(key).__name__}")
            parts.append(
                f"{json.dumps(key, ensure_ascii=False)}:{_exact_json_canonical_text(value[key])}"
            )
        return "{" + ",".join(parts) + "}"
    raise ValueError(f"unsupported JSON value type: {type(value).__name__}")


def _parse_tag_field(raw_tag: Any) -> List[str]:
    if raw_tag is None or raw_tag == "":
        return []
    candidate = raw_tag
    if isinstance(candidate, str):
        stripped = candidate.strip()
        if not stripped:
            return []
        try:
            candidate = json.loads(
                stripped,
                parse_float=Decimal,
                parse_constant=_reject_nonfinite_json_constant,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"invalid tag JSON: {exc}") from exc
    if not isinstance(candidate, list) or not all(isinstance(item, str) for item in candidate):
        raise ValueError(f"tag must be a JSON list of strings, got {raw_tag!r}")
    return list(candidate)


def _parse_details_field_with_raw(raw_details: Any) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Parse details JSON using exact Decimal numbers and return ``(parsed_obj, raw_json_text)``."""
    if raw_details is None or raw_details == "":
        return None, None
    if isinstance(raw_details, Mapping):
        obj = dict(raw_details)
        canonical = _exact_json_canonical_text(obj)
        return obj, canonical
    if isinstance(raw_details, str):
        stripped = raw_details.strip()
        if not stripped:
            return None, None
        try:
            parsed = json.loads(
                stripped,
                parse_float=Decimal,
                parse_constant=_reject_nonfinite_json_constant,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"invalid details JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("details must decode to a JSON object")
        # Validate every nested JSON value is finite & serializable without float loss.
        _exact_json_canonical_text(parsed)
        return parsed, stripped
    raise ValueError(f"unsupported details type: {type(raw_details).__name__}")


def _parse_details_field(raw_details: Any) -> Optional[Dict[str, Any]]:
    parsed, _raw_text = _parse_details_field_with_raw(raw_details)
    return parsed


def _validate_record_id(raw_id: Any, *, table: str) -> Optional[str]:
    if not isinstance(raw_id, str) or not raw_id:
        return None
    if raw_id != raw_id.strip():
        return None
    if not RECORD_ID_RE.fullmatch(raw_id):
        return None
    return raw_id


def _validate_account_strict(raw_account: Any) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Validate account slug strictly (no leading/trailing Unicode whitespace, canonical slug)."""
    if not isinstance(raw_account, str) or not raw_account:
        return None, "MISSING_ACCOUNT", f"account is missing or non-string: {raw_account!r}"
    if raw_account != raw_account.strip():
        return (
            None,
            "UNTRIMMED_ACCOUNT",
            f"account contains leading/trailing whitespace: {raw_account!r}",
        )
    if not ACCOUNT_SLUG_RE.fullmatch(raw_account):
        return (
            None,
            "INVALID_ACCOUNT_SLUG",
            f"account does not match canonical lowercase slug ^[a-z0-9][a-z0-9_-]{{0,63}}$: {raw_account!r}",
        )
    return raw_account, None, None


@contextmanager
def _isolated_data_dir_env(
    isolated_dir: Path,
    *,
    sqlite_path: Optional[Path] = None,
    effects_db_path: Optional[Path] = None,
    cutover_date: Optional[str] = None,
    storage_backend: Optional[str] = None,
) -> Iterator[None]:
    """Temporarily point config env vars to an isolated directory and restore cleanly."""
    overrides: dict[str, Optional[str]] = {
        "PM_DATA_DIR": str(isolated_dir.resolve()),
        "PM_SQLITE_DB_PATH": (
            str(sqlite_path.resolve())
            if sqlite_path is not None
            else str((isolated_dir / "portfolio.sqlite3").resolve())
        ),
        "PM_CASH_FLOW_EFFECTS_DB_PATH": (
            str(effects_db_path.resolve())
            if effects_db_path is not None
            else str((isolated_dir / "cash_flow_effects.sqlite3").resolve())
        ),
    }
    if cutover_date is not None:
        overrides["PM_CASH_FLOW_EFFECTS_CUTOVER_DATE"] = str(cutover_date)
    if storage_backend is not None:
        overrides["PM_STORAGE_BACKEND"] = str(storage_backend)

    previous = {key: os.environ.get(key) for key in overrides}
    try:
        for key, value in overrides.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, old_value in previous.items():
            if old_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_value


def _fetch_feishu_raw_tables(
    feishu_storage: Any,
    *,
    include_transactions: bool = True,
) -> tuple[Dict[str, List[Dict[str, Any]]], bool]:
    """Fetch complete raw Feishu records directly via client.list_records (no local cache).

    Always enforces ``require_complete=True`` so truncated/malformed pagination fails closed,
    and decodes JSON floating-point literals directly as exact ``Decimal`` (via ``parse_float``)
    when supported by the client.
    """
    client = getattr(feishu_storage, "client", None)
    list_records = getattr(client, "list_records", None)
    if not callable(list_records):
        raise MigrationError(
            "feishu_storage must expose client.list_records for fresh raw export",
            code="FEISHU_CLIENT_REQUIRED",
        )
    list_kwargs: Dict[str, Any] = {"require_complete": True}
    try:
        sig = inspect.signature(list_records)
        accepts_parse_float = "parse_float" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_parse_float = False
    if accepts_parse_float:
        list_kwargs["parse_float"] = _JsonFloatDecimal

    raw_tables: Dict[str, List[Dict[str, Any]]] = {}
    for table in CORE_FEISHU_TABLES:
        records = list_records(table, **list_kwargs)
        raw_tables[table] = [
            {
                "record_id": (rec or {}).get("record_id"),
                "fields": dict((rec or {}).get("fields") or {}),
            }
            for rec in (records or [])
        ]
    transactions_available = False
    if include_transactions:
        try:
            tx_records = list_records("transactions", **list_kwargs)
            raw_tables["transactions"] = [
                {
                    "record_id": (rec or {}).get("record_id"),
                    "fields": dict((rec or {}).get("fields") or {}),
                }
                for rec in (tx_records or [])
            ]
            transactions_available = True
        except Exception as exc:
            msg = str(exc).lower()
            if isinstance(exc, KeyError) or any(
                token in msg for token in ("not configured", "unknown table", "未配置", "keyerror")
            ):
                raw_tables["transactions"] = []
                transactions_available = False
            else:
                raise
    else:
        raw_tables["transactions"] = []
    return raw_tables, transactions_available


def _write_static_export(
    export_dir: Path,
    raw_tables: Mapping[str, List[Dict[str, Any]]],
    audit_report: Mapping[str, Any],
    *,
    transactions_available: bool,
) -> Dict[str, Any]:
    """Write a static, SHA-256-verified raw Feishu export directory."""
    resolved = export_dir.expanduser()
    if not resolved.is_absolute():
        resolved = Path.cwd() / resolved
    if resolved.exists():
        if not resolved.is_dir() or any(resolved.iterdir()):
            raise MigrationError(
                f"export directory already exists and is not empty: {resolved}",
                code="TARGET_DIR_NOT_EMPTY",
            )
    resolved.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(
        tempfile.mkdtemp(prefix=f".{resolved.name}.export-", dir=str(resolved.parent))
    )
    try:
        files_meta: Dict[str, Dict[str, Any]] = {}
        table_counts: Dict[str, int] = {}
        for table in ALL_FEISHU_TABLES:
            rows = list(raw_tables.get(table) or [])
            table_counts[table] = len(rows)
            filename = f"{table}.json"
            payload = {
                "table": table,
                "record_count": len(rows),
                "records": _json_safe(rows),
            }
            file_path = stage_dir / filename
            raw_bytes = (
                json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
                + b"\n"
            )
            file_path.write_bytes(raw_bytes)
            sha, size = _sha256_file(file_path)
            files_meta[filename] = {"sha256": sha, "size_bytes": size}

        audit_file = stage_dir / "audit_report.json"
        audit_bytes = (
            json.dumps(_json_safe(audit_report), ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
            + b"\n"
        )
        audit_file.write_bytes(audit_bytes)
        audit_sha, audit_size = _sha256_file(audit_file)
        files_meta["audit_report.json"] = {"sha256": audit_sha, "size_bytes": audit_size}

        manifest = {
            "manifest_version": EXPORT_MANIFEST_VERSION,
            "created_at_utc": utc_now_iso(),
            "transactions_available": transactions_available,
            "table_counts": table_counts,
            "files": files_meta,
        }
        manifest_bytes = (
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
            + b"\n"
        )
        manifest_path = stage_dir / "export_manifest.json"
        manifest_path.write_bytes(manifest_bytes)
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

        if resolved.exists():
            resolved.rmdir()
        stage_dir.rename(resolved)
        return {
            "export_dir": str(resolved),
            "manifest_path": str(resolved / "export_manifest.json"),
            "manifest_sha256": manifest_sha,
            "table_counts": table_counts,
        }
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def load_static_export(export_dir: Path | str) -> tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    """Verify and load a static Feishu export directory fail-closed."""
    resolved = Path(export_dir).expanduser().resolve()
    manifest_path = resolved / "export_manifest.json"
    if not manifest_path.is_file():
        raise MigrationError(
            f"static export is missing export_manifest.json: {resolved}",
            code="INVALID_STATIC_EXPORT",
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("manifest must be a JSON object")
    except (json.JSONDecodeError, ValueError) as exc:
        raise MigrationError(f"corrupt export_manifest.json: {exc}", code="INVALID_STATIC_EXPORT") from exc
    if manifest.get("manifest_version") != EXPORT_MANIFEST_VERSION:
        raise MigrationError(
            f"unsupported export_manifest version: {manifest.get('manifest_version')!r}",
            code="INVALID_STATIC_EXPORT",
        )
    files_meta = manifest.get("files")
    if not isinstance(files_meta, Mapping):
        raise MigrationError("export_manifest.json missing files map", code="INVALID_STATIC_EXPORT")

    for req_table in CORE_FEISHU_TABLES:
        if f"{req_table}.json" not in files_meta:
            raise MigrationError(
                f"export_manifest.json missing required table export: {req_table}.json",
                code="INVALID_STATIC_EXPORT",
            )

    for rel_name, meta in files_meta.items():
        candidate = (resolved / rel_name).resolve()
        try:
            candidate.relative_to(resolved)
        except ValueError as exc:
            raise MigrationError(f"illegal export file path: {rel_name}", code="INVALID_STATIC_EXPORT") from exc
        if not candidate.is_file():
            raise MigrationError(f"missing export file: {rel_name}", code="INVALID_STATIC_EXPORT")
        actual_sha, actual_size = _sha256_file(candidate)
        if actual_sha != meta.get("sha256") or actual_size != meta.get("size_bytes"):
            raise MigrationError(
                f"static export file tampered: {rel_name}",
                code="STATIC_EXPORT_TAMPERED",
            )

    raw_tables: Dict[str, List[Dict[str, Any]]] = {}
    for table in ALL_FEISHU_TABLES:
        table_file = resolved / f"{table}.json"
        if not table_file.is_file():
            raw_tables[table] = []
            continue
        payload = json.loads(
            table_file.read_text(encoding="utf-8"),
            parse_float=_JsonFloatDecimal,
        )
        records = payload.get("records")
        if not isinstance(records, list):
            raise MigrationError(f"corrupt {table}.json records list", code="INVALID_STATIC_EXPORT")
        raw_tables[table] = [
            {
                "record_id": (rec or {}).get("record_id"),
                "fields": dict((rec or {}).get("fields") or {}),
            }
            for rec in records
        ]
    return raw_tables, manifest


# ==============================================================================
# Phase 0: Audit Feishu + Local Workflow State
# ==============================================================================


def _paths_refer_to_same_target(path_a: Path, path_b: Path) -> bool:
    """Return True only when two paths resolve to the same canonical path (os.path.realpath).

    SQLite WAL sidecars (``-wal`` / ``-shm``) are bound to the canonical pathname rather than
    the inode of the main database file. Hardlinks to the same inode at different canonical paths
    therefore have independent WAL/SHM state and MUST NOT be merged via ``os.path.samefile``.
    Symlinks and path aliases resolving to the same canonical path remain deduplicated.
    """
    return Path(os.path.realpath(path_a)) == Path(os.path.realpath(path_b))


def _audit_local_workflow_state(
    *,
    data_dir: Optional[Path],
    effects_db_path: Optional[Path],
    extra_effects_db_paths: Sequence[Path] = (),
    compensation_log_paths: Sequence[Path] = (),
    missing_data_dir_error: Optional[str] = None,
    missing_effects_db_errors: Sequence[str] = (),
    effects_conflict_errors: Sequence[str] = (),
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Inspect local cash_flow_effects.sqlite3 and compensation_tasks.jsonl read-only."""
    blockers: List[Dict[str, Any]] = []
    summary: Dict[str, Any] = {
        "effects_db_path": str(effects_db_path) if effects_db_path is not None else None,
        "audited_effects_db_paths": [],
        "audited_compensation_log_paths": [],
        "effects_db_present": False,
        "applying_or_compensation_effects": [],
        "legacy_balance_mutating_ops_effects": [],
        "unresolved_compensation_tasks": [],
    }

    if missing_data_dir_error:
        blockers.append({
            "table": "local_workflow",
            "record_id": None,
            "code": "MISSING_DATA_DIR",
            "message": missing_data_dir_error,
        })

    for err_msg in missing_effects_db_errors:
        blockers.append({
            "table": "cash_flow_effects",
            "record_id": None,
            "code": "MISSING_EFFECTS_DB",
            "message": err_msg,
        })

    for err_msg in effects_conflict_errors:
        blockers.append({
            "table": "cash_flow_effects",
            "record_id": None,
            "code": "EFFECTS_DB_CONFIG_CONFLICT",
            "message": err_msg,
        })

    candidate_effects: List[Path] = []
    for cand in (effects_db_path, *extra_effects_db_paths):
        if cand is None or not cand.is_file():
            continue
        if any(_paths_refer_to_same_target(cand, existing) for existing in candidate_effects):
            continue
        candidate_effects.append(cand)

    for eff_path in candidate_effects:
        summary["effects_db_present"] = True
        summary["audited_effects_db_paths"].append(str(eff_path))
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _open_readonly(eff_path)
            _verify_sqlite_pragmas(conn, "cash_flow_effects.sqlite3")
            verify_effects_schema_readonly(conn, label="cash_flow_effects.sqlite3")
            rows = conn.execute(
                """
                SELECT effect_id, effect_kind, record_id, version, state, mode,
                       account, broker, currency, flow_date, source_hash, hash_contract_version, source_json
                FROM cash_flow_effects
                ORDER BY effect_kind ASC, record_id ASC, version ASC
                """
            ).fetchall()

            latest_by_key: Dict[tuple[str, str], sqlite3.Row] = {}
            for row in rows:
                kind = str(row["effect_kind"] or "")
                eff_id = str(row["effect_id"])
                rec_id = str(row["record_id"])
                state = str(row["state"] or "")
                if kind not in KNOWN_EFFECT_KINDS:
                    blockers.append({
                        "table": "cash_flow_effects",
                        "record_id": rec_id,
                        "effect_id": eff_id,
                        "code": "UNKNOWN_EFFECT_KIND",
                        "message": f"unknown effect_kind {kind!r} in cash_flow_effects.sqlite3",
                    })
                    continue
                latest_by_key[(kind, rec_id)] = row
                if state in {"applying", "compensation_pending"}:
                    entry = {
                        "effect_id": eff_id,
                        "effect_kind": kind,
                        "record_id": rec_id,
                        "version": int(row["version"]),
                        "state": state,
                        "mode": str(row["mode"] or ""),
                        "account": str(row["account"] or ""),
                        "effects_db_path": str(eff_path),
                    }
                    summary["applying_or_compensation_effects"].append(entry)
                    blockers.append({
                        "table": "cash_flow_effects",
                        "record_id": rec_id,
                        "effect_id": eff_id,
                        "effect_kind": kind,
                        "state": state,
                        "effects_db_path": str(eff_path),
                        "code": "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT",
                        "message": (
                            f"unresolved {state} effect ({kind}/{eff_id}) in {eff_path} must be audited and "
                            "finalized on the Feishu backend before cutover"
                        ),
                    })

            for (kind, rec_id), latest in sorted(latest_by_key.items()):
                state = str(latest["state"] or "")
                mode = str(latest["mode"] or "")
                eff_id = str(latest["effect_id"])
                if kind in {"cash_holding_external_change", "broker_cash_reconciliation"} and state in UNRESOLVED_STATES:
                    # Any unresolved broker_cash_reconciliation or balance-mutating
                    # cash_holding_external_change (mode != 'record_only') blocks migration
                    # per v7 §4.4.3(2) & §6.2(1).
                    if kind == "broker_cash_reconciliation" or mode != "record_only":
                        entry = {
                            "effect_id": eff_id,
                            "effect_kind": kind,
                            "record_id": rec_id,
                            "version": int(latest["version"]),
                            "state": state,
                            "mode": mode,
                            "account": str(latest["account"] or ""),
                        }
                        summary["legacy_balance_mutating_ops_effects"].append(entry)
                        if state not in {"applying", "compensation_pending"}:
                            blockers.append({
                                "table": "cash_flow_effects",
                                "record_id": rec_id,
                                "effect_id": eff_id,
                                "effect_kind": kind,
                                "state": state,
                                "mode": mode,
                                "code": "UNRESOLVED_LEGACY_OPS_EFFECT",
                                "message": (
                                    f"unresolved balance-mutating legacy operational effect "
                                    f"({kind}/{eff_id}, state={state}, mode={mode}) must be "
                                    "resolved on the Feishu backend before migrating to SQLite"
                                ),
                            })
        except Exception as exc:
            blockers.append({
                "table": "cash_flow_effects",
                "record_id": None,
                "code": "EFFECTS_DB_AUDIT_ERROR",
                "message": f"failed to audit cash_flow_effects.sqlite3 ({eff_path}): {exc}",
            })
        finally:
            if conn is not None:
                conn.close()

    candidate_comp_logs: List[Path] = []
    raw_comp_candidates: List[Path] = []
    if data_dir is not None and data_dir.is_dir():
        raw_comp_candidates.append(data_dir / "compensation_tasks.jsonl")
    raw_comp_candidates.extend(compensation_log_paths)
    for comp_cand in raw_comp_candidates:
        if any(_paths_refer_to_same_target(comp_cand, existing) for existing in candidate_comp_logs):
            continue
        candidate_comp_logs.append(comp_cand)

    for comp_path in candidate_comp_logs:
        if (comp_path.exists() or comp_path.is_symlink()) and not comp_path.is_file():
            blockers.append({
                "table": "compensation_tasks.jsonl",
                "record_id": None,
                "queue_file": str(comp_path),
                "code": "COMPENSATION_LOG_AUDIT_ERROR",
                "message": f"compensation_tasks.jsonl exists but is not a regular file: {comp_path}",
            })
        elif comp_path.is_file():
            summary["audited_compensation_log_paths"].append(str(comp_path))
            try:
                unresolved = CompensationService(queue_file=comp_path).list_tasks(include_resolved=False)
                for task in unresolved:
                    task_id = str(task.get("task_id") or "")
                    summary["unresolved_compensation_tasks"].append({
                        "task_id": task_id,
                        "status": task.get("status"),
                        "task_type": task.get("task_type"),
                        "account": task.get("account"),
                        "queue_file": str(comp_path),
                    })
                    blockers.append({
                        "table": "compensation_tasks.jsonl",
                        "record_id": task_id,
                        "queue_file": str(comp_path),
                        "code": "UNRESOLVED_COMPENSATION_TASK",
                        "message": (
                            f"unresolved compensation task {task_id} "
                            f"(status={task.get('status')}) in {comp_path}"
                        ),
                    })
            except Exception as exc:
                blockers.append({
                    "table": "compensation_tasks.jsonl",
                    "record_id": None,
                    "queue_file": str(comp_path),
                    "code": "COMPENSATION_LOG_AUDIT_ERROR",
                    "message": f"failed to read compensation_tasks.jsonl ({comp_path}): {exc}",
                })

    return blockers, summary


def _parse_and_audit_tables(
    raw_tables: Mapping[str, List[Dict[str, Any]]],
    *,
    data_dir: Optional[Path] = None,
    effects_db_path: Optional[Path] = None,
    extra_effects_db_paths: Sequence[Path] = (),
    compensation_log_paths: Sequence[Path] = (),
    missing_data_dir_error: Optional[str] = None,
    missing_effects_db_errors: Sequence[str] = (),
    effects_conflict_errors: Sequence[str] = (),
) -> Dict[str, Any]:
    """Validate all raw Feishu tables and produce normalized import-ready rows + audit report."""
    blockers: List[Dict[str, Any]] = []
    pending_reconcile_rows: List[Dict[str, Any]] = []
    format_notes: List[Dict[str, Any]] = []
    normalized_tables: Dict[str, List[Dict[str, Any]]] = {t: [] for t in ALL_FEISHU_TABLES}
    accounts_discovered: set[str] = set()
    account_brokers: Dict[str, set[str]] = defaultdict(set)

    # ---------- 1. holdings ----------
    seen_holding_rids: set[str] = set()
    seen_holding_keys: Dict[tuple[str, str, str], List[str]] = defaultdict(list)
    broker_variants_by_account: Dict[str, Dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    futu_brokers_by_account: Dict[str, set[str]] = defaultdict(set)

    for idx, rec in enumerate(raw_tables.get("holdings") or []):
        raw_rid = rec.get("record_id")
        fields = dict(rec.get("fields") or {})
        rid = _validate_record_id(raw_rid, table="holdings")
        if rid is None:
            blockers.append({
                "table": "holdings",
                "record_id": raw_rid,
                "row_index": idx,
                "code": "INVALID_RECORD_ID",
                "message": f"invalid holdings record_id: {raw_rid!r}",
            })
            continue
        if rid in seen_holding_rids:
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "code": "DUPLICATE_RECORD_ID",
                "message": f"duplicate holdings record_id: {rid}",
            })
            continue
        seen_holding_rids.add(rid)

        row_has_blocker = False
        account, acc_code, acc_msg = _validate_account_strict(fields.get("account"))
        if acc_code:
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "field": "account",
                "code": acc_code,
                "message": acc_msg,
            })
            row_has_blocker = True

        raw_broker = fields.get("broker")
        if not isinstance(raw_broker, str) or not raw_broker.strip():
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "field": "broker",
                "code": "MISSING_REQUIRED_FIELD",
                "message": f"holdings broker is missing or blank: {raw_broker!r}",
            })
            row_has_blocker = True
            broker_val = ""
        else:
            broker_val = raw_broker

        raw_asset_id = fields.get("asset_id")
        asset_id_val = "" if raw_asset_id is None else str(raw_asset_id).strip()
        if not asset_id_val:
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "field": "asset_id",
                "code": "MISSING_REQUIRED_FIELD",
                "message": "holdings asset_id is missing or blank",
            })
            row_has_blocker = True

        raw_asset_name = fields.get("asset_name")
        asset_name_val = "" if raw_asset_name is None else str(raw_asset_name).strip()
        if not asset_name_val:
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "field": "asset_name",
                "code": "MISSING_REQUIRED_FIELD",
                "message": "holdings asset_name is missing or blank",
            })
            row_has_blocker = True

        raw_asset_type = fields.get("asset_type")
        asset_type_val = "" if raw_asset_type is None else str(raw_asset_type).strip().lower()
        if asset_type_val not in _VALID_ASSET_TYPES:
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "field": "asset_type",
                "code": "INVALID_ASSET_TYPE",
                "message": f"invalid holdings asset_type: {raw_asset_type!r}",
            })
            row_has_blocker = True

        raw_currency = fields.get("currency")
        currency_val = "" if raw_currency is None else str(raw_currency).strip().upper()
        if not is_known_holding_currency(raw_currency):
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "field": "currency",
                "code": "INVALID_CURRENCY",
                "message": f"unknown or invalid holdings currency: {raw_currency!r}",
            })
            row_has_blocker = True

        qty_text = ""
        try:
            qty_dec = _parse_feishu_decimal(
                fields.get("quantity"),
                field_name="quantity",
                allow_thousands_commas=True,
            )
            cash_like = is_cash_like_holding(asset_id_val, asset_type_val or None)
            validate_holding_quantity(qty_dec, is_cash_like=cash_like, field_name="quantity")
            qty_text = canonical_holding_number(qty_dec)
            if _has_trailing_zero_difference(
                fields.get("quantity"),
                qty_text,
                allow_thousands_commas=True,
            ):
                format_notes.append({
                    "table": "holdings",
                    "record_id": rid,
                    "field": "quantity",
                    "raw": fields.get("quantity"),
                    "canonical": qty_text,
                    "note": "trailing_zero_normalized",
                })
        except (ValueError, NumericDomainError) as exc:
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "field": "quantity",
                "code": getattr(exc, "code", None) or "INVALID_QUANTITY",
                "message": str(exc),
            })
            row_has_blocker = True

        avg_cost_text: Optional[str] = None
        if fields.get("avg_cost") not in (None, ""):
            try:
                avg_dec = _parse_feishu_decimal(
                    fields.get("avg_cost"),
                    field_name="avg_cost",
                    allow_thousands_commas=True,
                )
                validate_price_or_cost(avg_dec, field_name="avg_cost", allow_zero=True)
                avg_cost_text = canonical_holding_number(avg_dec)
                if _has_trailing_zero_difference(
                    fields.get("avg_cost"),
                    avg_cost_text,
                    allow_thousands_commas=True,
                ):
                    format_notes.append({
                        "table": "holdings",
                        "record_id": rid,
                        "field": "avg_cost",
                        "raw": fields.get("avg_cost"),
                        "canonical": avg_cost_text,
                        "note": "trailing_zero_normalized",
                    })
            except (ValueError, NumericDomainError) as exc:
                blockers.append({
                    "table": "holdings",
                    "record_id": rid,
                    "field": "avg_cost",
                    "code": getattr(exc, "code", None) or "INVALID_AVG_COST",
                    "message": str(exc),
                })
                row_has_blocker = True

        multiplier_val: Optional[int] = None
        if fields.get("contract_multiplier") not in (None, ""):
            try:
                multiplier_val = validate_contract_multiplier(
                    fields.get("contract_multiplier"),
                    field_name="contract_multiplier",
                )
            except (ValueError, NumericDomainError) as exc:
                blockers.append({
                    "table": "holdings",
                    "record_id": rid,
                    "field": "contract_multiplier",
                    "code": getattr(exc, "code", None) or "INVALID_CONTRACT_MULTIPLIER",
                    "message": str(exc),
                })
                row_has_blocker = True

        asset_class_val: Optional[str] = None
        if fields.get("asset_class") not in (None, ""):
            ac_str = str(fields.get("asset_class")).strip()
            if ac_str not in _VALID_ASSET_CLASSES:
                blockers.append({
                    "table": "holdings",
                    "record_id": rid,
                    "field": "asset_class",
                    "code": "INVALID_ASSET_CLASS",
                    "message": f"invalid asset_class: {fields.get('asset_class')!r}",
                })
                row_has_blocker = True
            else:
                asset_class_val = ac_str

        industry_val: Optional[str] = None
        if fields.get("industry") not in (None, ""):
            ind_str = str(fields.get("industry")).strip()
            if ind_str not in _VALID_INDUSTRIES:
                blockers.append({
                    "table": "holdings",
                    "record_id": rid,
                    "field": "industry",
                    "code": "INVALID_INDUSTRY",
                    "message": f"invalid industry: {fields.get('industry')!r}",
                })
                row_has_blocker = True
            else:
                industry_val = ind_str

        tags_list: List[str] = []
        try:
            tags_list = _parse_tag_field(fields.get("tag"))
        except ValueError as exc:
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "field": "tag",
                "code": "INVALID_TAG_JSON",
                "message": str(exc),
            })
            row_has_blocker = True

        legacy_created_at: Optional[str] = None
        legacy_updated_at: Optional[str] = None
        try:
            legacy_created_at, legacy_created_at_raw_json, created_note = encode_source_timestamp(fields.get("created_at"))
            if created_note:
                format_notes.append({
                    "table": "holdings",
                    "record_id": rid,
                    "field": "created_at",
                    "note": created_note,
                })
            legacy_updated_at, legacy_updated_at_raw_json, updated_note = encode_source_timestamp(fields.get("updated_at"))
            if updated_note:
                format_notes.append({
                    "table": "holdings",
                    "record_id": rid,
                    "field": "updated_at",
                    "note": updated_note,
                })
            elif legacy_updated_at is None:
                format_notes.append({
                    "table": "holdings",
                    "record_id": rid,
                    "field": "updated_at",
                    "note": "preserved_null",
                })
        except ValueError as exc:
            blockers.append({
                "table": "holdings",
                "record_id": rid,
                "field": "updated_at",
                "code": "INVALID_TIMESTAMP",
                "message": str(exc),
            })
            row_has_blocker = True

        if account is not None and broker_val:
            accounts_discovered.add(account)
            account_brokers[account].add(broker_val)
            seen_holding_keys[(account, broker_val, asset_id_val)].append(rid)
            norm_key = _normalize_broker_nfkc_key(broker_val)
            broker_variants_by_account[account][norm_key].add(broker_val)
            if _broker_semantic_family(broker_val) == "futu":
                futu_brokers_by_account[account].add(broker_val)

        if not row_has_blocker and account is not None:
            normalized_tables["holdings"].append({
                "record_id": rid,
                "account": account,
                "broker": broker_val,
                "asset_id": asset_id_val,
                "asset_name": asset_name_val,
                "asset_type": asset_type_val,
                "quantity": qty_text,
                "avg_cost": avg_cost_text,
                "contract_multiplier": multiplier_val,
                "currency": currency_val,
                "asset_class": asset_class_val,
                "industry": industry_val,
                "tag_json": json.dumps(tags_list, ensure_ascii=False, separators=(",", ":")),
                "legacy_created_at": legacy_created_at,
                "legacy_created_at_raw_json": legacy_created_at_raw_json,
                "legacy_updated_at": legacy_updated_at,
                "legacy_updated_at_raw_json": legacy_updated_at_raw_json,
            })

    for (acc, brk, aid), rids in sorted(seen_holding_keys.items()):
        if len(rids) > 1:
            blockers.append({
                "table": "holdings",
                "record_ids": sorted(rids),
                "account": acc,
                "broker": brk,
                "asset_id": aid,
                "code": "HOLDINGS_DUPLICATE_BUSINESS_KEY",
                "message": f"duplicate holdings (account, broker, asset_id)=({acc!r}, {brk!r}, {aid!r}): {rids}",
            })

    for acc, variants_map in sorted(broker_variants_by_account.items()):
        for norm_key, raw_variants in sorted(variants_map.items()):
            if len(raw_variants) > 1:
                blockers.append({
                    "table": "holdings",
                    "account": acc,
                    "broker_variants": sorted(raw_variants),
                    "normalized_key": norm_key,
                    "code": "BROKER_VARIANT_CONFLICT",
                    "message": (
                        f"account {acc!r} has NFKC/whitespace/casefold conflicting broker names: "
                        f"{sorted(raw_variants)}"
                    ),
                })

    for acc, futu_names in sorted(futu_brokers_by_account.items()):
        if len(futu_names) > 1:
            blockers.append({
                "table": "holdings",
                "account": acc,
                "broker_variants": sorted(futu_names),
                "code": "FUTU_FAMILY_BROKER_CONFLICT",
                "message": (
                    f"account {acc!r} mixes multiple Futu-family broker names "
                    f"(e.g. English/Chinese/Moomoo variants): {sorted(futu_names)}"
                ),
            })

    # ---------- 2. cash_flow ----------
    seen_cf_rids: set[str] = set()
    seen_cf_dedup_keys: Dict[str, List[str]] = defaultdict(list)
    raw_cf_records_for_audit: List[RawCashFlowRecord] = []
    pending_cash_flow_raw_sources: Dict[str, Dict[str, Any]] = {}

    for idx, rec in enumerate(raw_tables.get("cash_flow") or []):
        raw_rid = rec.get("record_id")
        fields = dict(rec.get("fields") or {})
        rid = _validate_record_id(raw_rid, table="cash_flow")
        if rid is None:
            blockers.append({
                "table": "cash_flow",
                "record_id": raw_rid,
                "row_index": idx,
                "code": "INVALID_RECORD_ID",
                "message": f"invalid cash_flow record_id: {raw_rid!r}",
            })
            continue
        if rid in seen_cf_rids:
            blockers.append({
                "table": "cash_flow",
                "record_id": rid,
                "code": "DUPLICATE_RECORD_ID",
                "message": f"duplicate cash_flow record_id: {rid}",
            })
            continue
        seen_cf_rids.add(rid)

        row_has_blocker = False
        account, acc_code, acc_msg = _validate_account_strict(fields.get("account"))
        if acc_code:
            blockers.append({
                "table": "cash_flow",
                "record_id": rid,
                "field": "account",
                "code": acc_code,
                "message": acc_msg,
            })
            row_has_blocker = True

        # Preserve raw broker verbatim (even if padded with spaces on pending rows) for L1 lossless parity.
        raw_broker = fields.get("broker")
        if not isinstance(raw_broker, str) or not raw_broker.strip():
            blockers.append({
                "table": "cash_flow",
                "record_id": rid,
                "field": "broker",
                "code": "MISSING_REQUIRED_FIELD",
                "message": f"cash_flow broker is missing or blank: {raw_broker!r}",
            })
            row_has_blocker = True
            broker_val = ""
        else:
            broker_val = raw_broker

        flow_date_iso = ""
        try:
            flow_date_iso = _parse_feishu_iso_date(fields.get("flow_date"), field_name="flow_date")
        except ValueError as exc:
            blockers.append({
                "table": "cash_flow",
                "record_id": rid,
                "field": "flow_date",
                "code": "INVALID_FLOW_DATE",
                "message": str(exc),
            })
            row_has_blocker = True

        raw_currency = fields.get("currency")
        currency_val = "" if raw_currency is None else str(raw_currency).strip().upper()
        if currency_val not in _VALID_CASH_FLOW_CURRENCIES:
            blockers.append({
                "table": "cash_flow",
                "record_id": rid,
                "field": "currency",
                "code": "INVALID_CURRENCY",
                "message": f"cash_flow currency must be one of {sorted(_VALID_CASH_FLOW_CURRENCIES)}, got {raw_currency!r}",
            })
            row_has_blocker = True

        amount_dec: Optional[Decimal] = None
        amount_text = ""
        try:
            amount_dec = _parse_feishu_decimal(fields.get("amount"), field_name="amount")
            validate_cash_amount(amount_dec, field_name="amount")
            if amount_dec == 0:
                raise ValueError("cash_flow amount must be nonzero")
            amount_text = canonical_holding_number(amount_dec)
            if _has_trailing_zero_difference(fields.get("amount"), amount_text):
                format_notes.append({
                    "table": "cash_flow",
                    "record_id": rid,
                    "field": "amount",
                    "raw": fields.get("amount"),
                    "canonical": amount_text,
                    "note": "trailing_zero_normalized",
                })
        except (ValueError, NumericDomainError) as exc:
            blockers.append({
                "table": "cash_flow",
                "record_id": rid,
                "field": "amount",
                "code": getattr(exc, "code", None) or "INVALID_AMOUNT",
                "message": str(exc),
            })
            row_has_blocker = True

        # Optional system fields (may be NULL on legal pending rows)
        raw_flow_type = fields.get("flow_type")
        flow_type_val: Optional[str] = None
        if raw_flow_type not in (None, ""):
            ft_str = str(raw_flow_type).strip().upper()
            if ft_str not in CASH_FLOW_TYPES:
                blockers.append({
                    "table": "cash_flow",
                    "record_id": rid,
                    "field": "flow_type",
                    "code": "INVALID_FLOW_TYPE",
                    "message": f"invalid flow_type: {raw_flow_type!r}",
                })
                row_has_blocker = True
            else:
                flow_type_val = ft_str
                if amount_dec is not None:
                    expected_ft = "DEPOSIT" if amount_dec > 0 else "WITHDRAW"
                    if flow_type_val != expected_ft:
                        blockers.append({
                            "table": "cash_flow",
                            "record_id": rid,
                            "field": "flow_type",
                            "code": "FLOW_TYPE_DIRECTION_CONFLICT",
                            "message": f"flow_type={flow_type_val} conflicts with amount={amount_text} (expected {expected_ft})",
                        })
                        row_has_blocker = True

        exchange_rate_dec: Optional[Decimal] = None
        exchange_rate_text: Optional[str] = None
        if fields.get("exchange_rate") not in (None, ""):
            try:
                exchange_rate_dec = _parse_feishu_decimal(fields.get("exchange_rate"), field_name="exchange_rate")
                if exchange_rate_dec <= 0:
                    raise ValueError("exchange_rate must be > 0")
                if currency_val == "CNY" and exchange_rate_dec != Decimal("1"):
                    raise ValueError(f"CNY exchange_rate must equal 1, got {exchange_rate_dec}")
                exchange_rate_text = canonical_holding_number(exchange_rate_dec)
            except ValueError as exc:
                blockers.append({
                    "table": "cash_flow",
                    "record_id": rid,
                    "field": "exchange_rate",
                    "code": "INVALID_EXCHANGE_RATE",
                    "message": str(exc),
                })
                row_has_blocker = True

        cny_amount_dec: Optional[Decimal] = None
        cny_amount_text: Optional[str] = None
        if fields.get("cny_amount") not in (None, ""):
            try:
                cny_amount_dec = _parse_feishu_decimal(fields.get("cny_amount"), field_name="cny_amount")
                validate_cash_amount(cny_amount_dec, field_name="cny_amount")
                cny_amount_text = canonical_holding_number(cny_amount_dec)
                if amount_dec is not None and exchange_rate_dec is not None:
                    expected_cny = (amount_dec * exchange_rate_dec).quantize(
                        CASH_FLOW_MONEY_QUANT,
                        rounding=ROUND_HALF_UP,
                    )
                    if cny_amount_dec.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP) != expected_cny:
                        blockers.append({
                            "table": "cash_flow",
                            "record_id": rid,
                            "field": "cny_amount",
                            "code": "CNY_AMOUNT_MISMATCH",
                            "message": f"cny_amount={cny_amount_text} disagrees with amount*exchange_rate={expected_cny}",
                        })
                        row_has_blocker = True
            except (ValueError, NumericDomainError) as exc:
                blockers.append({
                    "table": "cash_flow",
                    "record_id": rid,
                    "field": "cny_amount",
                    "code": getattr(exc, "code", None) or "INVALID_CNY_AMOUNT",
                    "message": str(exc),
                })
                row_has_blocker = True

        raw_dedup = fields.get("dedup_key")
        dedup_key_val: Optional[str] = None
        if raw_dedup is not None:
            if not isinstance(raw_dedup, str):
                blockers.append({
                    "table": "cash_flow",
                    "record_id": rid,
                    "field": "dedup_key",
                    "stored_dedup_key": raw_dedup,
                    "code": "CASH_FLOW_STALE_DEDUP_KEY",
                    "message": f"non-null dedup_key must be a string, got {type(raw_dedup).__name__}",
                })
                row_has_blocker = True
            else:
                # Preserve exact raw non-NULL dedup_key without trimming (v7 §6.2).
                dedup_key_val = raw_dedup
                if dedup_key_val:
                    seen_cf_dedup_keys[dedup_key_val].append(rid)

        raw_source = fields.get("source")
        source_val: Optional[str] = (
            str(raw_source).strip() if raw_source is not None and str(raw_source).strip() != "" else None
        )
        raw_remark = fields.get("remark")
        remark_val: Optional[str] = (
            str(raw_remark) if raw_remark is not None and str(raw_remark) != "" else None
        )

        source_updated_at: Optional[str] = None
        try:
            source_updated_at, source_updated_at_raw_json, upd_note = encode_source_timestamp(fields.get("updated_at"))
            if upd_note:
                format_notes.append({
                    "table": "cash_flow",
                    "record_id": rid,
                    "field": "updated_at",
                    "note": upd_note,
                })
            elif source_updated_at is None:
                format_notes.append({
                    "table": "cash_flow",
                    "record_id": rid,
                    "field": "updated_at",
                    "note": "preserved_null",
                })
        except ValueError as exc:
            blockers.append({
                "table": "cash_flow",
                "record_id": rid,
                "field": "updated_at",
                "code": "INVALID_TIMESTAMP",
                "message": str(exc),
            })
            row_has_blocker = True

        # Validate raw manual fields directly against the domain ManualCashFlowFacts contract FIRST
        # (prevents any cleaned/rewritten amount text like '-5,00' or '1 2' from bypassing contract checks).
        raw_manual_record = RawCashFlowRecord(
            record_id=rid,
            raw_fields={
                field_name: fields.get(field_name)
                for field_name in CASH_FLOW_CANONICAL_FIELDS
            },
            source="feishu",
        )
        raw_cf_records_for_audit.append(raw_manual_record)

        manual_facts, manual_issues = ManualCashFlowFacts.validate(raw_manual_record)
        if manual_issues:
            blocked_fields_for_row = {
                b.get("field")
                for b in blockers
                if b.get("table") == "cash_flow" and b.get("record_id") == rid
            }
            for issue in manual_issues:
                if issue.field not in blocked_fields_for_row:
                    blockers.append({
                        "table": "cash_flow",
                        "record_id": rid,
                        "field": issue.field,
                        "code": issue.reason_code,
                        "message": issue.message,
                    })
                    blocked_fields_for_row.add(issue.field)
            row_has_blocker = True

        if dedup_key_val is not None:
            if manual_facts is not None:
                expected_key = manual_facts.expected_dedup_key
                if dedup_key_val != expected_key:
                    blockers.append({
                        "table": "cash_flow",
                        "record_id": rid,
                        "field": "dedup_key",
                        "stored_dedup_key": dedup_key_val,
                        "expected_dedup_key": expected_key,
                        "code": "CASH_FLOW_STALE_DEDUP_KEY",
                        "message": (
                            f"non-null dedup_key disagrees with expected_dedup_key "
                            f"(stored={dedup_key_val!r}, expected={expected_key!r}); "
                            "run `pm cash-flow reconcile` before migrating"
                        ),
                    })
                    row_has_blocker = True
            elif not dedup_key_val.strip() or dedup_key_val != dedup_key_val.strip():
                blockers.append({
                    "table": "cash_flow",
                    "record_id": rid,
                    "field": "dedup_key",
                    "stored_dedup_key": dedup_key_val,
                    "code": "CASH_FLOW_STALE_DEDUP_KEY",
                    "message": (
                        f"non-null dedup_key is blank or has surrounding whitespace: {dedup_key_val!r}"
                    ),
                })
                row_has_blocker = True

        if account is not None:
            accounts_discovered.add(account)

        if not row_has_blocker and account is not None and manual_facts is not None:
            missing_system_fields = [
                fname
                for fname, fval in (
                    ("flow_type", flow_type_val),
                    ("dedup_key", dedup_key_val),
                    ("exchange_rate", exchange_rate_text),
                    ("cny_amount", cny_amount_text),
                    ("source", source_val),
                )
                if fval is None
            ]
            cf_normalized_row = {
                "record_id": rid,
                "flow_date": flow_date_iso,
                "account": account,
                "broker": broker_val,
                "amount": amount_text,
                "currency": currency_val,
                "flow_type": flow_type_val,
                "exchange_rate": exchange_rate_text,
                "cny_amount": cny_amount_text,
                "dedup_key": dedup_key_val,
                "source": source_val,
                "remark": remark_val,
                "source_updated_at": source_updated_at,
                "source_updated_at_raw_json": source_updated_at_raw_json,
            }
            if missing_system_fields:
                pending_reconcile_rows.append({
                    "record_id": rid,
                    "account": account,
                    "flow_date": flow_date_iso,
                    "broker": broker_val,
                    "amount": amount_text,
                    "currency": currency_val,
                    "missing_fields": missing_system_fields,
                })
                pending_cash_flow_raw_sources[rid] = {
                    "row_fingerprint": pending_cash_flow_row_fingerprint(cf_normalized_row),
                    "raw_fields": {
                        field_name: _preserve_pending_raw_field_value(fields.get(field_name))
                        for field_name in CASH_FLOW_CANONICAL_FIELDS
                    },
                }

            normalized_tables["cash_flow"].append(cf_normalized_row)

    # Dual strict check #1: CashFlowManualDatasetAudit (catches NULL+NULL, NULL+non-null,
    # non-null+non-null, and whitespace-padded broker duplicates!).
    cf_dataset_audit = CashFlowManualDatasetAudit.build(raw_cf_records_for_audit)
    for dup_group in cf_dataset_audit.duplicate_groups:
        blockers.append({
            "table": "cash_flow",
            "record_ids": list(dup_group.record_ids),
            "expected_dedup_key": dup_group.expected_dedup_key,
            "account": dup_group.account,
            "broker": dup_group.broker,
            "flow_date": dup_group.flow_date.isoformat(),
            "code": "CASH_FLOW_DUPLICATE_BUSINESS_KEY",
            "message": (
                f"duplicate cash_flow expected business key {dup_group.expected_dedup_key}: "
                f"record_ids={list(dup_group.record_ids)}"
            ),
        })

    for dk, rids in sorted(seen_cf_dedup_keys.items()):
        if len(rids) > 1:
            blockers.append({
                "table": "cash_flow",
                "record_ids": sorted(rids),
                "dedup_key": dk,
                "code": "CASH_FLOW_DUPLICATE_DEDUP_KEY",
                "message": f"duplicate stored cash_flow dedup_key {dk}: {sorted(rids)}",
            })

    # ---------- 3. nav_history ----------
    seen_nav_rids: set[str] = set()
    seen_nav_keys: Dict[tuple[str, str], List[str]] = defaultdict(list)
    nav_details_raw_texts: Dict[str, Optional[str]] = {}

    for idx, rec in enumerate(raw_tables.get("nav_history") or []):
        raw_rid = rec.get("record_id")
        fields = dict(rec.get("fields") or {})
        rid = _validate_record_id(raw_rid, table="nav_history")
        if rid is None:
            blockers.append({
                "table": "nav_history",
                "record_id": raw_rid,
                "row_index": idx,
                "code": "INVALID_RECORD_ID",
                "message": f"invalid nav_history record_id: {raw_rid!r}",
            })
            continue
        if rid in seen_nav_rids:
            blockers.append({
                "table": "nav_history",
                "record_id": rid,
                "code": "DUPLICATE_RECORD_ID",
                "message": f"duplicate nav_history record_id: {rid}",
            })
            continue
        seen_nav_rids.add(rid)

        row_has_blocker = False
        account, acc_code, acc_msg = _validate_account_strict(fields.get("account"))
        if acc_code:
            blockers.append({
                "table": "nav_history",
                "record_id": rid,
                "field": "account",
                "code": acc_code,
                "message": acc_msg,
            })
            row_has_blocker = True

        nav_date_iso = ""
        try:
            nav_date_iso = _parse_feishu_iso_date(fields.get("date"), field_name="date")
        except ValueError as exc:
            blockers.append({
                "table": "nav_history",
                "record_id": rid,
                "field": "date",
                "code": "INVALID_NAV_DATE",
                "message": str(exc),
            })
            row_has_blocker = True

        details_obj: Optional[Dict[str, Any]] = None
        details_json: Optional[str] = None
        details_raw_text: Optional[str] = None
        try:
            details_obj, details_raw_text = _parse_details_field_with_raw(fields.get("details"))
            if details_obj is not None:
                details_json = _exact_json_canonical_text(details_obj)
        except ValueError as exc:
            blockers.append({
                "table": "nav_history",
                "record_id": rid,
                "field": "details",
                "code": "INVALID_DETAILS_JSON",
                "message": str(exc),
            })
            row_has_blocker = True

        numeric_values: Dict[str, Optional[str]] = {}
        for col in _NAV_NUMERIC_COLUMNS:
            raw_val = fields.get(col)
            if col in {"total_value", "shares", "nav"}:
                try:
                    dec = _parse_feishu_decimal(
                        raw_val,
                        field_name=col,
                        allow_thousands_commas=True,
                    )
                    canonical = canonical_holding_number(dec)
                    numeric_values[col] = canonical
                    if _has_trailing_zero_difference(
                        raw_val,
                        canonical,
                        allow_thousands_commas=True,
                    ):
                        format_notes.append({
                            "table": "nav_history",
                            "record_id": rid,
                            "field": col,
                            "raw": raw_val,
                            "canonical": canonical,
                            "note": "trailing_zero_normalized",
                        })
                except ValueError as exc:
                    blockers.append({
                        "table": "nav_history",
                        "record_id": rid,
                        "field": col,
                        "code": "INVALID_NAV_NUMERIC",
                        "message": str(exc),
                    })
                    row_has_blocker = True
                    numeric_values[col] = None
            else:
                try:
                    dec_opt = _parse_optional_decimal(
                        raw_val,
                        field_name=col,
                        allow_thousands_commas=True,
                    )
                    if dec_opt is None:
                        numeric_values[col] = None
                    else:
                        canonical = canonical_holding_number(dec_opt)
                        numeric_values[col] = canonical
                        if _has_trailing_zero_difference(
                            raw_val,
                            canonical,
                            allow_thousands_commas=True,
                        ):
                            format_notes.append({
                                "table": "nav_history",
                                "record_id": rid,
                                "field": col,
                                "raw": raw_val,
                                "canonical": canonical,
                                "note": "trailing_zero_normalized",
                            })
                except ValueError as exc:
                    blockers.append({
                        "table": "nav_history",
                        "record_id": rid,
                        "field": col,
                        "code": "INVALID_NAV_NUMERIC",
                        "message": str(exc),
                    })
                    row_has_blocker = True
                    numeric_values[col] = None

        source_updated_at: Optional[str] = None
        try:
            source_updated_at, source_updated_at_raw_json, upd_note = encode_source_timestamp(fields.get("updated_at"))
            if upd_note:
                format_notes.append({
                    "table": "nav_history",
                    "record_id": rid,
                    "field": "updated_at",
                    "note": upd_note,
                })
            elif source_updated_at is None:
                format_notes.append({
                    "table": "nav_history",
                    "record_id": rid,
                    "field": "updated_at",
                    "note": "preserved_null",
                })
        except ValueError as exc:
            blockers.append({
                "table": "nav_history",
                "record_id": rid,
                "field": "updated_at",
                "code": "INVALID_TIMESTAMP",
                "message": str(exc),
            })
            row_has_blocker = True

        if account is not None and nav_date_iso:
            accounts_discovered.add(account)
            seen_nav_keys[(account, nav_date_iso)].append(rid)

        if not row_has_blocker and account is not None:
            normalized_tables["nav_history"].append({
                "record_id": rid,
                "account": account,
                "date": nav_date_iso,
                **numeric_values,
                "details_json": details_json,
                "source_updated_at": source_updated_at,
                "source_updated_at_raw_json": source_updated_at_raw_json,
            })
            nav_details_raw_texts[rid] = details_raw_text

    for (acc, dt_str), rids in sorted(seen_nav_keys.items()):
        if len(rids) > 1:
            blockers.append({
                "table": "nav_history",
                "record_ids": sorted(rids),
                "account": acc,
                "date": dt_str,
                "code": "NAV_HISTORY_DUPLICATE_BUSINESS_KEY",
                "message": f"duplicate nav_history (account, date)=({acc!r}, {dt_str!r}): {sorted(rids)}",
            })

    # ---------- 4. holdings_snapshot ----------
    seen_snap_rids: set[str] = set()
    seen_snap_keys: Dict[tuple[str, str, str, str], List[str]] = defaultdict(list)
    seen_snap_dedup: Dict[str, List[str]] = defaultdict(list)

    for idx, rec in enumerate(raw_tables.get("holdings_snapshot") or []):
        raw_rid = rec.get("record_id")
        fields = dict(rec.get("fields") or {})
        rid = _validate_record_id(raw_rid, table="holdings_snapshot")
        if rid is None:
            blockers.append({
                "table": "holdings_snapshot",
                "record_id": raw_rid,
                "row_index": idx,
                "code": "INVALID_RECORD_ID",
                "message": f"invalid holdings_snapshot record_id: {raw_rid!r}",
            })
            continue
        if rid in seen_snap_rids:
            blockers.append({
                "table": "holdings_snapshot",
                "record_id": rid,
                "code": "DUPLICATE_RECORD_ID",
                "message": f"duplicate holdings_snapshot record_id: {rid}",
            })
            continue
        seen_snap_rids.add(rid)

        row_has_blocker = False
        account, acc_code, acc_msg = _validate_account_strict(fields.get("account"))
        if acc_code:
            blockers.append({
                "table": "holdings_snapshot",
                "record_id": rid,
                "field": "account",
                "code": acc_code,
                "message": acc_msg,
            })
            row_has_blocker = True

        as_of_iso = ""
        try:
            as_of_iso = _parse_feishu_iso_date(fields.get("as_of"), field_name="as_of")
        except ValueError as exc:
            blockers.append({
                "table": "holdings_snapshot",
                "record_id": rid,
                "field": "as_of",
                "code": "INVALID_AS_OF",
                "message": str(exc),
            })
            row_has_blocker = True

        asset_id_val = "" if fields.get("asset_id") is None else str(fields.get("asset_id")).strip()
        broker_val = "" if fields.get("broker") is None else str(fields.get("broker")).strip()
        raw_snap_dedup = fields.get("dedup_key")
        dedup_key_val = "" if raw_snap_dedup is None else str(raw_snap_dedup)
        raw_snap_currency = fields.get("currency")
        currency_val = "" if raw_snap_currency is None else str(raw_snap_currency).strip().upper()
        for fname, fval in (
            ("asset_id", asset_id_val),
            ("broker", broker_val),
        ):
            if not fval:
                blockers.append({
                    "table": "holdings_snapshot",
                    "record_id": rid,
                    "field": fname,
                    "code": "MISSING_REQUIRED_FIELD",
                    "message": f"holdings_snapshot {fname} is missing or blank",
                })
                row_has_blocker = True
        if not isinstance(raw_snap_dedup, str) or not dedup_key_val.strip():
            blockers.append({
                "table": "holdings_snapshot",
                "record_id": rid,
                "field": "dedup_key",
                "code": "MISSING_REQUIRED_FIELD",
                "message": "holdings_snapshot dedup_key is missing or blank",
            })
            row_has_blocker = True
        elif dedup_key_val != dedup_key_val.strip():
            blockers.append({
                "table": "holdings_snapshot",
                "record_id": rid,
                "field": "dedup_key",
                "code": "INVALID_DEDUP_KEY",
                "message": f"holdings_snapshot dedup_key has leading/trailing whitespace: {raw_snap_dedup!r}",
            })
            row_has_blocker = True
        if not is_known_holding_currency(raw_snap_currency):
            blockers.append({
                "table": "holdings_snapshot",
                "record_id": rid,
                "field": "currency",
                "code": "INVALID_CURRENCY",
                "message": f"unknown or invalid holdings_snapshot currency: {raw_snap_currency!r}",
            })
            row_has_blocker = True

        snap_nums: Dict[str, Optional[str]] = {}
        try:
            qty_dec = _parse_feishu_decimal(
                fields.get("quantity"),
                field_name="quantity",
                allow_thousands_commas=True,
            )
            validate_holding_quantity(
                qty_dec,
                is_cash_like=is_cash_like_holding(asset_id_val, None),
                field_name="quantity",
            )
            snap_nums["quantity"] = canonical_holding_number(qty_dec)
        except (ValueError, NumericDomainError) as exc:
            blockers.append({
                "table": "holdings_snapshot",
                "record_id": rid,
                "field": "quantity",
                "code": getattr(exc, "code", None) or "INVALID_QUANTITY",
                "message": str(exc),
            })
            row_has_blocker = True

        for price_field in ("price", "cny_price"):
            try:
                p_dec = _parse_feishu_decimal(
                    fields.get(price_field),
                    field_name=price_field,
                    allow_thousands_commas=True,
                )
                validate_price_or_cost(p_dec, field_name=price_field, allow_zero=True)
                snap_nums[price_field] = canonical_holding_number(p_dec)
            except (ValueError, NumericDomainError) as exc:
                blockers.append({
                    "table": "holdings_snapshot",
                    "record_id": rid,
                    "field": price_field,
                    "code": getattr(exc, "code", None) or "INVALID_PRICE",
                    "message": str(exc),
                })
                row_has_blocker = True

        try:
            mv_dec = _parse_feishu_decimal(
                fields.get("market_value_cny"),
                field_name="market_value_cny",
                allow_thousands_commas=True,
            )
            if decimal_scale(mv_dec) > 2:
                raise NumericDomainError(
                    "market_value_cny allows at most 2 decimal places",
                    code="CASH_PRECISION_EXCEEDED",
                    field="market_value_cny",
                )
            snap_nums["market_value_cny"] = canonical_holding_number(mv_dec)
        except (ValueError, NumericDomainError) as exc:
            blockers.append({
                "table": "holdings_snapshot",
                "record_id": rid,
                "field": "market_value_cny",
                "code": getattr(exc, "code", None) or "INVALID_MARKET_VALUE",
                "message": str(exc),
            })
            row_has_blocker = True

        avg_cost_text = None
        if fields.get("avg_cost") not in (None, ""):
            try:
                ac_dec = _parse_feishu_decimal(
                    fields.get("avg_cost"),
                    field_name="avg_cost",
                    allow_thousands_commas=True,
                )
                validate_price_or_cost(ac_dec, field_name="avg_cost", allow_zero=True)
                avg_cost_text = canonical_holding_number(ac_dec)
            except (ValueError, NumericDomainError) as exc:
                blockers.append({
                    "table": "holdings_snapshot",
                    "record_id": rid,
                    "field": "avg_cost",
                    "code": getattr(exc, "code", None) or "INVALID_AVG_COST",
                    "message": str(exc),
                })
                row_has_blocker = True

        multiplier_val = None
        if fields.get("contract_multiplier") not in (None, ""):
            try:
                multiplier_val = validate_contract_multiplier(
                    fields.get("contract_multiplier"),
                    field_name="contract_multiplier",
                )
            except (ValueError, NumericDomainError) as exc:
                blockers.append({
                    "table": "holdings_snapshot",
                    "record_id": rid,
                    "field": "contract_multiplier",
                    "code": getattr(exc, "code", None) or "INVALID_CONTRACT_MULTIPLIER",
                    "message": str(exc),
                })
                row_has_blocker = True

        if account is not None and as_of_iso and asset_id_val and broker_val:
            accounts_discovered.add(account)
            seen_snap_keys[(as_of_iso, account, asset_id_val, broker_val)].append(rid)
        if dedup_key_val:
            seen_snap_dedup[dedup_key_val].append(rid)

        if not row_has_blocker and account is not None:
            normalized_tables["holdings_snapshot"].append({
                "record_id": rid,
                "as_of": as_of_iso,
                "account": account,
                "asset_id": asset_id_val,
                "broker": broker_val,
                "quantity": snap_nums["quantity"],
                "currency": currency_val,
                "price": snap_nums["price"],
                "cny_price": snap_nums["cny_price"],
                "market_value_cny": snap_nums["market_value_cny"],
                "dedup_key": dedup_key_val,
                "asset_name": str(fields["asset_name"]) if fields.get("asset_name") not in (None, "") else None,
                "avg_cost": avg_cost_text,
                "contract_multiplier": multiplier_val,
                "source": str(fields["source"]) if fields.get("source") not in (None, "") else None,
                "remark": str(fields["remark"]) if fields.get("remark") not in (None, "") else None,
            })

    for (as_of, acc, aid, brk), rids in sorted(seen_snap_keys.items()):
        if len(rids) > 1:
            blockers.append({
                "table": "holdings_snapshot",
                "record_ids": sorted(rids),
                "as_of": as_of,
                "account": acc,
                "asset_id": aid,
                "broker": brk,
                "code": "SNAPSHOT_DUPLICATE_BUSINESS_KEY",
                "message": (
                    f"duplicate holdings_snapshot (as_of, account, asset_id, broker)="
                    f"({as_of!r}, {acc!r}, {aid!r}, {brk!r}): {sorted(rids)}"
                ),
            })

    for dk, rids in sorted(seen_snap_dedup.items()):
        if len(rids) > 1:
            blockers.append({
                "table": "holdings_snapshot",
                "record_ids": sorted(rids),
                "dedup_key": dk,
                "code": "SNAPSHOT_DUPLICATE_DEDUP_KEY",
                "message": f"duplicate holdings_snapshot dedup_key {dk}: {sorted(rids)}",
            })

    # ---------- 5. optional transactions_archive ----------
    seen_tx_rids: set[str] = set()
    seen_tx_req: Dict[tuple[str, str], List[str]] = defaultdict(list)
    seen_tx_dedup: Dict[str, List[str]] = defaultdict(list)

    for idx, rec in enumerate(raw_tables.get("transactions") or []):
        raw_rid = rec.get("record_id")
        fields = dict(rec.get("fields") or {})
        rid = _validate_record_id(raw_rid, table="transactions")
        if rid is None:
            blockers.append({
                "table": "transactions",
                "record_id": raw_rid,
                "row_index": idx,
                "code": "INVALID_RECORD_ID",
                "message": f"invalid transactions record_id: {raw_rid!r}",
            })
            continue
        if rid in seen_tx_rids:
            blockers.append({
                "table": "transactions",
                "record_id": rid,
                "code": "DUPLICATE_RECORD_ID",
                "message": f"duplicate transactions record_id: {rid}",
            })
            continue
        seen_tx_rids.add(rid)

        row_has_blocker = False
        tx_date_iso = ""
        try:
            tx_date_iso = _parse_feishu_iso_date(fields.get("tx_date"), field_name="tx_date")
        except ValueError as exc:
            blockers.append({
                "table": "transactions",
                "record_id": rid,
                "field": "tx_date",
                "code": "INVALID_TX_DATE",
                "message": str(exc),
            })
            row_has_blocker = True

        req_id = str(fields.get("request_id") or "").strip()
        dk = str(fields.get("dedup_key") or "").strip()
        tx_type = str(fields.get("tx_type") or "").strip()
        aid = str(fields.get("asset_id") or "").strip()
        acc = str(fields.get("account") or "").strip()
        curr = str(fields.get("currency") or "").strip().upper()
        for fname, fval in (
            ("request_id", req_id),
            ("dedup_key", dk),
            ("tx_type", tx_type),
            ("asset_id", aid),
            ("account", acc),
            ("currency", curr),
        ):
            if not fval:
                blockers.append({
                    "table": "transactions",
                    "record_id": rid,
                    "field": fname,
                    "code": "MISSING_REQUIRED_FIELD",
                    "message": f"transactions {fname} is missing or blank",
                })
                row_has_blocker = True

        qty_str = ""
        price_str = ""
        amount_str: Optional[str] = None
        fee_str: Optional[str] = None
        try:
            qty_str = canonical_holding_number(
                _parse_feishu_decimal(
                    fields.get("quantity"),
                    field_name="quantity",
                    allow_thousands_commas=True,
                )
            )
            price_str = canonical_holding_number(
                _parse_feishu_decimal(
                    fields.get("price"),
                    field_name="price",
                    allow_thousands_commas=True,
                )
            )
            amt_opt = _parse_optional_decimal(
                fields.get("amount"),
                field_name="amount",
                allow_thousands_commas=True,
            )
            amount_str = canonical_holding_number(amt_opt) if amt_opt is not None else None
            fee_opt = _parse_optional_decimal(
                fields.get("fee"),
                field_name="fee",
                allow_thousands_commas=True,
            )
            fee_str = canonical_holding_number(fee_opt) if fee_opt is not None else None
        except ValueError as exc:
            blockers.append({
                "table": "transactions",
                "record_id": rid,
                "code": "INVALID_TX_NUMERIC",
                "message": str(exc),
            })
            row_has_blocker = True

        if acc and req_id:
            seen_tx_req[(acc, req_id)].append(rid)
        if dk:
            seen_tx_dedup[dk].append(rid)

        if not row_has_blocker:
            normalized_tables["transactions"].append({
                "record_id": rid,
                "request_id": req_id,
                "dedup_key": dk,
                "tx_date": tx_date_iso,
                "tx_type": tx_type,
                "asset_id": aid,
                "account": acc,
                "quantity": qty_str,
                "price": price_str,
                "currency": curr,
                "asset_name": str(fields["asset_name"]) if fields.get("asset_name") not in (None, "") else None,
                "asset_type": str(fields["asset_type"]) if fields.get("asset_type") not in (None, "") else None,
                "market": str(fields["market"]) if fields.get("market") not in (None, "") else None,
                "amount": amount_str,
                "fee": fee_str,
                "remark": str(fields["remark"]) if fields.get("remark") not in (None, "") else None,
            })

    for (acc, req_id), rids in sorted(seen_tx_req.items()):
        if len(rids) > 1:
            blockers.append({
                "table": "transactions",
                "record_ids": sorted(rids),
                "account": acc,
                "request_id": req_id,
                "code": "TX_DUPLICATE_REQUEST_ID",
                "message": f"duplicate transactions (account, request_id)=({acc!r}, {req_id!r})",
            })
    for dk, rids in sorted(seen_tx_dedup.items()):
        if len(rids) > 1:
            blockers.append({
                "table": "transactions",
                "record_ids": sorted(rids),
                "dedup_key": dk,
                "code": "TX_DUPLICATE_DEDUP_KEY",
                "message": f"duplicate transactions dedup_key {dk}",
            })

    # ---------- 6. Local workflow & compensation audit ----------
    workflow_blockers, workflow_summary = _audit_local_workflow_state(
        data_dir=data_dir,
        effects_db_path=effects_db_path,
        extra_effects_db_paths=extra_effects_db_paths,
        compensation_log_paths=compensation_log_paths,
        missing_data_dir_error=missing_data_dir_error,
        missing_effects_db_errors=missing_effects_db_errors,
        effects_conflict_errors=effects_conflict_errors,
    )
    blockers.extend(workflow_blockers)

    table_counts = {t: len(raw_tables.get(t) or []) for t in ALL_FEISHU_TABLES}
    return {
        "ok": len(blockers) == 0,
        "blocker_count": len(blockers),
        "blockers": blockers,
        "pending_reconcile_count": len(pending_reconcile_rows),
        "pending_reconcile_rows": pending_reconcile_rows,
        "format_normalization_notes": format_notes,
        "table_counts": table_counts,
        "accounts_discovered": sorted(accounts_discovered),
        "account_brokers": {k: sorted(v) for k, v in sorted(account_brokers.items())},
        "workflow_audit": workflow_summary,
        "normalized_tables": normalized_tables,
        "pending_cash_flow_raw_sources": pending_cash_flow_raw_sources,
        "nav_details_raw_texts": nav_details_raw_texts,
    }


def _resolve_local_workflow_audit_targets(
    *,
    data_dir: Optional[Path | str],
    effects_db_path: Optional[Path | str],
    reject_explicit_config_conflict: bool = False,
) -> Dict[str, Any]:
    """Resolve and strictly validate local workflow DB, data_dir & compensation log audit targets (closes R02).

    Rules:
      - Explicitly supplied ``effects_db_path`` MUST exist and be a regular file.
      - Explicitly supplied ``data_dir`` MUST exist and be a directory.
      - Regardless of whether ``effects_db_path`` is explicitly passed, the active configured
        ``cash_flow.effects.db_path`` (required when configured) and default-layout
        ``cash_flow_effects.sqlite3`` under both explicit ``data_dir`` and effective configured
        ``data_dir`` are registered and audited FIRST (before any explicit ``effects_db_path``),
        deduplicated strictly by canonical path (``os.path.realpath``), along with associated
        ``compensation_tasks.jsonl`` logs.
      - During ``apply`` (``reject_explicit_config_conflict=True``), an explicit ``effects_db_path``
        whose canonical path (``os.path.realpath``) differs from the active configured or active
        default-layout effects DB is rejected (including hardlinks, which have independent WAL/SHM
        sidecars; symlinks and path aliases resolving to the same canonical path remain allowed).
      - Actively configured ``cash_flow.effects.cutover_date`` requires an existing effects DB.
      - Offline environments with none of the above configured and no effects DB file present
        continue to report ``effects_db_present=False`` without false blockers.
    """
    missing_data_dir_error: Optional[str] = None
    missing_effects_db_errors: List[str] = []
    effects_conflict_errors: List[str] = []
    effects_targets: List[Path] = []
    seen_missing_keys: set[str] = set()
    seen_conflict_keys: set[str] = set()

    def _register_effects(candidate: Path, *, required: bool, label: str) -> None:
        if candidate.is_file():
            if any(_paths_refer_to_same_target(candidate, existing) for existing in effects_targets):
                return
            effects_targets.append(candidate)
            return
        real_key = os.path.realpath(candidate)
        if candidate.exists() or candidate.is_symlink():
            if real_key not in seen_missing_keys:
                seen_missing_keys.add(real_key)
                missing_effects_db_errors.append(
                    f"{label} exists but is not a regular file: {candidate}"
                )
        elif required:
            if real_key not in seen_missing_keys:
                seen_missing_keys.add(real_key)
                missing_effects_db_errors.append(f"{label} does not exist: {candidate}")

    configured_data_dir = config.get_data_dir().resolve()
    resolved_data: Optional[Path]
    if data_dir is not None:
        if isinstance(data_dir, str) and not data_dir.strip():
            resolved_data = None
            missing_data_dir_error = "explicit data_dir is blank"
        else:
            resolved_data = Path(data_dir).expanduser().resolve()
            if not resolved_data.is_dir():
                missing_data_dir_error = (
                    f"explicit data_dir does not exist or is not a directory: {resolved_data}"
                )
    else:
        resolved_data = configured_data_dir

    configured_effects_raw = config.get("cash_flow.effects.db_path")
    has_configured_effects = bool(
        configured_effects_raw is not None and str(configured_effects_raw).strip()
    )
    configured_cutover_raw = config.get("cash_flow.effects.cutover_date")
    has_configured_cutover = bool(
        configured_cutover_raw is not None and str(configured_cutover_raw).strip()
    )
    configured_effects = CashFlowEffectStore.resolve_db_path().resolve()
    data_dir_effects = (
        (resolved_data / "cash_flow_effects.sqlite3").resolve()
        if resolved_data is not None
        else None
    )

    # Always register active configured and default-layout effects DBs FIRST (canonical paths),
    # so the active workflow DB is always audited first and never shadowed by --effects-db.
    if has_configured_effects:
        _register_effects(
            configured_effects,
            required=True,
            label="configured cash_flow.effects.db_path",
        )
        if data_dir_effects is not None and not _paths_refer_to_same_target(
            data_dir_effects, configured_effects
        ):
            _register_effects(
                data_dir_effects,
                required=False,
                label="data_dir cash_flow_effects.sqlite3",
            )
        configured_default_effects = (configured_data_dir / "cash_flow_effects.sqlite3").resolve()
        if not _paths_refer_to_same_target(configured_default_effects, configured_effects) and (
            data_dir_effects is None
            or not _paths_refer_to_same_target(configured_default_effects, data_dir_effects)
        ):
            _register_effects(
                configured_default_effects,
                required=False,
                label="configured data_dir cash_flow_effects.sqlite3",
            )
    else:
        if data_dir_effects is not None:
            _register_effects(
                data_dir_effects,
                required=has_configured_cutover,
                label=(
                    "data_dir cash_flow_effects.sqlite3"
                    if data_dir is not None
                    else "configured cash_flow_effects.sqlite3"
                ),
            )
        if data_dir_effects is None or not _paths_refer_to_same_target(
            configured_effects, data_dir_effects
        ):
            _register_effects(
                configured_effects,
                required=has_configured_cutover if data_dir is None else False,
                label="configured cash_flow_effects.sqlite3",
            )

    explicit_effects: Optional[Path] = None
    if effects_db_path is not None:
        if isinstance(effects_db_path, str) and not effects_db_path.strip():
            missing_effects_db_errors.append("explicit effects_db_path is blank")
        else:
            explicit_effects = Path(effects_db_path).expanduser().resolve()
            _register_effects(explicit_effects, required=True, label="explicit effects_db_path")

    if reject_explicit_config_conflict and explicit_effects is not None:
        conflict_candidates: List[tuple[Path, str]] = []
        if has_configured_effects:
            conflict_candidates.append((configured_effects, "configured cash_flow.effects.db_path"))
        else:
            if data_dir_effects is not None and (
                data_dir_effects.exists() or data_dir_effects.is_symlink()
            ):
                conflict_candidates.append(
                    (data_dir_effects, "active data_dir cash_flow_effects.sqlite3")
                )
            if configured_effects.exists() or configured_effects.is_symlink():
                conflict_candidates.append(
                    (configured_effects, "active configured cash_flow_effects.sqlite3")
                )

        for active_path, active_label in conflict_candidates:
            if _paths_refer_to_same_target(explicit_effects, active_path):
                continue
            conflict_key = os.path.realpath(active_path)
            if conflict_key in seen_conflict_keys:
                continue
            seen_conflict_keys.add(conflict_key)
            effects_conflict_errors.append(
                f"explicit effects_db_path ({explicit_effects}) conflicts with {active_label} "
                f"({active_path}); omit --effects-db or pass the active effects DB during apply"
            )

    if effects_targets:
        primary_effects: Optional[Path] = effects_targets[0]
        extra_effects = list(effects_targets[1:])
    elif has_configured_effects:
        primary_effects = configured_effects
        extra_effects = []
    elif data_dir_effects is not None:
        primary_effects = data_dir_effects
        extra_effects = []
    elif explicit_effects is not None:
        primary_effects = explicit_effects
        extra_effects = []
    else:
        primary_effects = configured_effects
        extra_effects = []

    compensation_log_paths: List[Path] = []

    def _register_comp_dir(cand_dir: Optional[Path]) -> None:
        if cand_dir is None or not cand_dir.is_dir():
            return
        comp_path = (cand_dir / "compensation_tasks.jsonl").resolve()
        if any(_paths_refer_to_same_target(comp_path, existing) for existing in compensation_log_paths):
            return
        compensation_log_paths.append(comp_path)

    _register_comp_dir(resolved_data)
    _register_comp_dir(configured_data_dir)
    if has_configured_effects:
        _register_comp_dir(configured_effects.parent)
    for eff_target in effects_targets:
        _register_comp_dir(eff_target.parent)

    return {
        "data_dir": resolved_data,
        "effects_db_path": primary_effects,
        "extra_effects_db_paths": extra_effects,
        "compensation_log_paths": compensation_log_paths,
        "missing_data_dir_error": missing_data_dir_error,
        "missing_effects_db_errors": missing_effects_db_errors,
        "effects_conflict_errors": effects_conflict_errors,
    }


def _resolve_local_workflow_paths(
    *,
    data_dir: Optional[Path | str],
    effects_db_path: Optional[Path | str],
    operation_db_path: Optional[Path | str] = None,
) -> tuple[Optional[Path], Optional[Path], Optional[Path]]:
    resolved_data = (
        Path(data_dir).expanduser().resolve()
        if data_dir is not None
        else config.get_data_dir().resolve()
    )
    resolved_effects = (
        Path(effects_db_path).expanduser().resolve()
        if effects_db_path is not None
        else (
            resolved_data / "cash_flow_effects.sqlite3"
            if data_dir is not None
            else CashFlowEffectStore.resolve_db_path().resolve()
        )
    )
    resolved_op = (
        Path(operation_db_path).expanduser().resolve()
        if operation_db_path is not None
        else (
            resolved_data / "pm_operation_state.sqlite3"
            if data_dir is not None
            else OperationStateStore.resolve_db_path().resolve()
        )
    )
    return resolved_data, resolved_effects, resolved_op


def audit_feishu_for_migration(
    *,
    feishu_storage: Any = None,
    from_export_dir: Optional[Path | str] = None,
    export_dir: Optional[Path | str] = None,
    include_transactions: bool = True,
    data_dir: Optional[Path | str] = None,
    effects_db_path: Optional[Path | str] = None,
    check_local_workflow: bool = True,
) -> Dict[str, Any]:
    """Phase 0: Full pre-migration audit of Feishu tables and local workflow state."""
    if feishu_storage is not None and from_export_dir is not None:
        raise ValueError("specify either feishu_storage or from_export_dir, not both")

    if from_export_dir is not None:
        raw_tables, export_manifest = load_static_export(from_export_dir)
        transactions_available = bool(export_manifest.get("transactions_available", False))
        source_mode = "static_export"
    else:
        if feishu_storage is None:
            from src.feishu_storage import FeishuStorage

            feishu_storage = FeishuStorage()
        raw_tables, transactions_available = _fetch_feishu_raw_tables(
            feishu_storage,
            include_transactions=include_transactions,
        )
        source_mode = "live_feishu"

    workflow_targets: Dict[str, Any] = {
        "data_dir": None,
        "effects_db_path": None,
        "extra_effects_db_paths": (),
        "compensation_log_paths": (),
        "missing_data_dir_error": None,
        "missing_effects_db_errors": (),
        "effects_conflict_errors": (),
    }
    if check_local_workflow:
        workflow_targets = _resolve_local_workflow_audit_targets(
            data_dir=data_dir,
            effects_db_path=effects_db_path,
            reject_explicit_config_conflict=False,
        )

    parsed = _parse_and_audit_tables(
        raw_tables,
        data_dir=workflow_targets["data_dir"],
        effects_db_path=workflow_targets["effects_db_path"],
        extra_effects_db_paths=workflow_targets["extra_effects_db_paths"],
        compensation_log_paths=workflow_targets["compensation_log_paths"],
        missing_data_dir_error=workflow_targets["missing_data_dir_error"],
        missing_effects_db_errors=workflow_targets["missing_effects_db_errors"],
        effects_conflict_errors=workflow_targets["effects_conflict_errors"],
    )
    report: Dict[str, Any] = {
        "success": parsed["ok"],
        "ok": parsed["ok"],
        "phase": "phase0_audit_feishu",
        "source_mode": source_mode,
        "transactions_available": transactions_available,
        "blocker_count": parsed["blocker_count"],
        "blockers": parsed["blockers"],
        "pending_reconcile_count": parsed["pending_reconcile_count"],
        "pending_reconcile_rows": parsed["pending_reconcile_rows"],
        "format_normalization_notes": parsed["format_normalization_notes"],
        "table_counts": parsed["table_counts"],
        "accounts_discovered": parsed["accounts_discovered"],
        "account_brokers": parsed["account_brokers"],
        "workflow_audit": parsed["workflow_audit"],
    }

    if export_dir is not None:
        export_info = _write_static_export(
            Path(export_dir),
            raw_tables,
            report,
            transactions_available=transactions_available,
        )
        report["export"] = export_info

    return report


# ==============================================================================
# Phase 1: Atomic Lossless Import + Same-Starting-Point Shadow Scan & FX Check
# ==============================================================================


def _derive_account_metadata(
    account: str,
    *,
    brokers: Iterable[str],
    futu_profiles: Mapping[str, Any],
    futu_evidence_store: Optional[FutuSyncEvidenceStore],
) -> Dict[str, Any]:
    """Derive sync_mode and account_kind strictly from real evidence (v7 §4.1(1))."""
    broker_list = list(brokers)
    has_futu_profile = account in futu_profiles
    manages_cash = bool(
        futu_evidence_store is not None and futu_evidence_store.cash_write(account) is not None
    )
    has_futu_evidence = has_futu_profile or manages_cash
    has_futu_broker = any(_broker_semantic_family(b) == "futu" for b in broker_list)
    has_non_futu_broker = any(_broker_semantic_family(b) == "non_futu" for b in broker_list)

    if (has_futu_evidence or has_futu_broker) and has_non_futu_broker:
        sync_mode = "hybrid"
        account_kind = "standard"
    elif has_futu_evidence or has_futu_broker:
        sync_mode = "futu_opend"
        account_kind = "broker_synced"
    else:
        sync_mode = "manual"
        account_kind = "manual"

    online_sync_at_utc: Optional[str] = None
    if futu_evidence_store is not None:
        latest_receipt = futu_evidence_store.latest(account)
        if isinstance(latest_receipt, Mapping) and latest_receipt.get("success") is True:
            for ts_key in ("synced_at_utc", "completed_at_utc", "recorded_at_utc", "captured_at_utc"):
                val = latest_receipt.get(ts_key)
                if isinstance(val, str) and val.strip():
                    online_sync_at_utc = val.strip()
                    break

    return {
        "account_id": account,
        "display_name": account,
        "account_kind": account_kind,
        "base_currency": "CNY",
        "sync_mode": sync_mode,
        "nav_enabled": 1,
        "start_year": None,
        "online_sync_at_utc": online_sync_at_utc,
        "manual_snapshot_at_utc": None,
        "status": "active",
        "notes": None,
    }


def _canonical_table_digest(table_name: str, rows: Sequence[Mapping[str, Any]]) -> str:
    ordered = sorted(rows, key=lambda item: str(item.get("record_id") or ""))
    return _sha256_canonical({"table": table_name, "rows": ordered})


def import_feishu_to_sqlite(
    *,
    target_path: Path | str,
    feishu_storage: Any = None,
    from_export_dir: Optional[Path | str] = None,
    include_transactions: bool = True,
    dry_run: bool = True,
    confirm: bool = False,
    data_dir: Optional[Path | str] = None,
    effects_db_path: Optional[Path | str] = None,
    futu_profiles: Optional[Mapping[str, Any]] = None,
    check_local_workflow: bool = True,
) -> Dict[str, Any]:
    """Phase 1: Single-transaction lossless import from Feishu (or static export) to fresh SQLite."""
    if not dry_run and not confirm:
        raise ValueError("import-feishu --apply requires --confirm")
    if not dry_run and not check_local_workflow:
        raise MigrationError(
            "import-feishu --apply cannot bypass local workflow/compensation audit (v7 §6.2); "
            "--skip-workflow-audit is only permitted for diagnostic --dry-run preview",
            code="WORKFLOW_AUDIT_REQUIRED",
        )
    if feishu_storage is not None and from_export_dir is not None:
        raise ValueError("specify either feishu_storage or from_export_dir, not both")

    resolved_target = Path(target_path).expanduser()
    if not resolved_target.is_absolute():
        resolved_target = Path.cwd() / resolved_target
    if resolved_target.is_symlink() or resolved_target.exists():
        raise MigrationError(
            f"import target must be a brand-new path and already exists: {resolved_target}",
            code="TARGET_ALREADY_EXISTS",
        )

    if from_export_dir is not None:
        raw_tables, export_manifest = load_static_export(from_export_dir)
        transactions_available = bool(export_manifest.get("transactions_available", False))
        source_mode = "static_export"
    else:
        if feishu_storage is None:
            from src.feishu_storage import FeishuStorage

            feishu_storage = FeishuStorage()
        raw_tables, transactions_available = _fetch_feishu_raw_tables(
            feishu_storage,
            include_transactions=include_transactions,
        )
        source_mode = "live_feishu"

    resolved_data: Optional[Path] = None
    workflow_targets: Dict[str, Any] = {
        "data_dir": None,
        "effects_db_path": None,
        "extra_effects_db_paths": (),
        "compensation_log_paths": (),
        "missing_data_dir_error": None,
        "missing_effects_db_errors": (),
        "effects_conflict_errors": (),
    }
    if check_local_workflow:
        workflow_targets = _resolve_local_workflow_audit_targets(
            data_dir=data_dir,
            effects_db_path=effects_db_path,
            reject_explicit_config_conflict=not dry_run,
        )
        resolved_data = workflow_targets["data_dir"]
    elif data_dir is not None:
        resolved_data = Path(data_dir).expanduser().resolve()

    parsed = _parse_and_audit_tables(
        raw_tables,
        data_dir=workflow_targets["data_dir"] if check_local_workflow else None,
        effects_db_path=workflow_targets["effects_db_path"] if check_local_workflow else None,
        extra_effects_db_paths=(
            workflow_targets["extra_effects_db_paths"] if check_local_workflow else ()
        ),
        compensation_log_paths=(
            workflow_targets["compensation_log_paths"] if check_local_workflow else ()
        ),
        missing_data_dir_error=(
            workflow_targets["missing_data_dir_error"] if check_local_workflow else None
        ),
        missing_effects_db_errors=(
            workflow_targets["missing_effects_db_errors"] if check_local_workflow else ()
        ),
        effects_conflict_errors=(
            workflow_targets["effects_conflict_errors"] if check_local_workflow else ()
        ),
    )
    if not parsed["ok"]:
        raise MigrationError(
            f"Feishu audit failed with {parsed['blocker_count']} hard blocker(s); refusing import",
            code="AUDIT_BLOCKED",
            details={
                "blocker_count": parsed["blocker_count"],
                "blockers": parsed["blockers"],
            },
        )

    profiles_map = (
        dict(futu_profiles)
        if futu_profiles is not None
        else dict(config.get("futu.profiles", {}) or {})
    )
    futu_store = (
        FutuSyncEvidenceStore(root=resolved_data / "futu_sync_receipts")
        if resolved_data is not None
        else FutuSyncEvidenceStore()
    )
    normalized = parsed["normalized_tables"]
    accounts_plan = [
        _derive_account_metadata(
            acc,
            brokers=parsed["account_brokers"].get(acc, ()),
            futu_profiles=profiles_map,
            futu_evidence_store=futu_store,
        )
        for acc in parsed["accounts_discovered"]
    ]
    table_digests = {
        table: _canonical_table_digest(table, normalized[table])
        for table in ALL_FEISHU_TABLES
    }
    row_counts = {table: len(normalized[table]) for table in ALL_FEISHU_TABLES}
    row_counts["accounts"] = len(accounts_plan)

    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "applied": False,
            "source_mode": source_mode,
            "transactions_available": transactions_available,
            "target": str(resolved_target),
            "accounts": accounts_plan,
            "row_counts": row_counts,
            "table_digests": table_digests,
            "pending_reconcile_count": parsed["pending_reconcile_count"],
            "pending_reconcile_rows": parsed["pending_reconcile_rows"],
            "format_normalization_notes": parsed["format_normalization_notes"],
            "message": "Preview only; re-run with --apply --confirm to write SQLite staging database.",
        }

    # Atomic staging write -> single BEGIN IMMEDIATE transaction -> close -> rename -> RO verify.
    resolved_target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{resolved_target.name}.import-",
        suffix=".sqlite3",
        dir=str(resolved_target.parent),
    )
    os.close(fd)
    staging_path = Path(tmp_name)
    # Remove empty placeholder so apply_migrations creates with clean 0o600 & WAL.
    staging_path.unlink(missing_ok=True)
    import_ts = utc_now_iso()
    try:
        conn_mgr = SqliteConnectionManager(staging_path, data_dir=resolved_data)
        apply_migrations(conn_mgr)

        with conn_mgr.write_transaction() as conn:
            # 1. Insert accounts
            for acc_row in accounts_plan:
                conn.execute(
                    """
                    INSERT INTO accounts(
                        account_id, display_name, account_kind, base_currency,
                        sync_mode, nav_enabled, start_year, online_sync_at_utc,
                        manual_snapshot_at_utc, status, notes, created_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        acc_row["account_id"],
                        acc_row["display_name"],
                        acc_row["account_kind"],
                        acc_row["base_currency"],
                        acc_row["sync_mode"],
                        acc_row["nav_enabled"],
                        acc_row["start_year"],
                        acc_row["online_sync_at_utc"],
                        acc_row["manual_snapshot_at_utc"],
                        acc_row["status"],
                        acc_row["notes"],
                        import_ts,
                        import_ts,
                    ),
                )

            # 2. Insert holdings (preserve record_id, exact Decimal text, legacy timestamps)
            for row in normalized["holdings"]:
                conn.execute(
                    """
                    INSERT INTO holdings(
                        record_id, account, broker, asset_id, asset_name, asset_type,
                        quantity, avg_cost, contract_multiplier, currency,
                        asset_class, industry, tag_json, data_source,
                        online_sync_at_utc, manual_snapshot_at_utc,
                        snapshot_as_of, source_snapshot_id, row_version,
                        legacy_created_at, legacy_updated_at,
                        created_at_utc, updated_at_utc, imported_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'feishu_import', NULL, NULL, NULL, NULL, 1, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["record_id"],
                        row["account"],
                        row["broker"],
                        row["asset_id"],
                        row["asset_name"],
                        row["asset_type"],
                        row["quantity"],
                        row["avg_cost"],
                        row["contract_multiplier"],
                        row["currency"],
                        row["asset_class"],
                        row["industry"],
                        row["tag_json"],
                        row["legacy_created_at"],
                        row["legacy_updated_at"],
                        import_ts,
                        import_ts,
                        import_ts,
                    ),
                )

            # 3. Insert cash_flow (preserve record_id, verbatim raw broker, NULL pending fields, source_updated_at)
            for row in normalized["cash_flow"]:
                conn.execute(
                    """
                    INSERT INTO cash_flow(
                        record_id, flow_date, account, broker, amount, currency,
                        flow_type, exchange_rate, cny_amount, dedup_key, source, remark,
                        client_request_id, request_digest, source_updated_at,
                        created_at_utc, updated_at_utc, imported_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?)
                    """,
                    (
                        row["record_id"],
                        row["flow_date"],
                        row["account"],
                        row["broker"],
                        row["amount"],
                        row["currency"],
                        row["flow_type"],
                        row["exchange_rate"],
                        row["cny_amount"],
                        row["dedup_key"],
                        row["source"],
                        row["remark"],
                        row["source_updated_at"],
                        import_ts,
                        import_ts,
                        import_ts,
                    ),
                )

            # 4. Insert nav_history (preserve record_id, exact Decimal text, lossless raw details_json, source_updated_at)
            nav_details_raw_texts = parsed.get("nav_details_raw_texts") or {}
            for row in normalized["nav_history"]:
                stored_details_json = (
                    nav_details_raw_texts[row["record_id"]]
                    if row["record_id"] in nav_details_raw_texts
                    else row["details_json"]
                )
                conn.execute(
                    """
                    INSERT INTO nav_history(
                        record_id, account, date, total_value, shares, nav,
                        cash_value, stock_value, fund_value,
                        cn_stock_value, us_stock_value, hk_stock_value,
                        stock_weight, cash_weight, cash_flow, share_change,
                        mtd_nav_change, ytd_nav_change, pnl, mtd_pnl, ytd_pnl,
                        details_json, source_updated_at,
                        created_at_utc, updated_at_utc, imported_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["record_id"],
                        row["account"],
                        row["date"],
                        row["total_value"],
                        row["shares"],
                        row["nav"],
                        row["cash_value"],
                        row["stock_value"],
                        row["fund_value"],
                        row["cn_stock_value"],
                        row["us_stock_value"],
                        row["hk_stock_value"],
                        row["stock_weight"],
                        row["cash_weight"],
                        row["cash_flow"],
                        row["share_change"],
                        row["mtd_nav_change"],
                        row["ytd_nav_change"],
                        row["pnl"],
                        row["mtd_pnl"],
                        row["ytd_pnl"],
                        stored_details_json,
                        row["source_updated_at"],
                        import_ts,
                        import_ts,
                        import_ts,
                    ),
                )

            for table, columns in (("holdings", ("legacy_created_at_raw_json", "legacy_updated_at_raw_json")),
                                   ("cash_flow", ("source_updated_at_raw_json",)),
                                   ("nav_history", ("source_updated_at_raw_json",))):
                for row in normalized[table]:
                    assignments = ", ".join(f"{column} = ?" for column in columns)
                    conn.execute(f"UPDATE {table} SET {assignments} WHERE record_id = ?",
                                 tuple(row[column] for column in columns) + (row["record_id"],))

            # 5. Insert holdings_snapshot
            for row in normalized["holdings_snapshot"]:
                conn.execute(
                    """
                    INSERT INTO holdings_snapshot(
                        record_id, as_of, account, asset_id, broker,
                        quantity, currency, price, cny_price, market_value_cny,
                        dedup_key, asset_name, avg_cost, contract_multiplier,
                        source, remark, created_at_utc, imported_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["record_id"],
                        row["as_of"],
                        row["account"],
                        row["asset_id"],
                        row["broker"],
                        row["quantity"],
                        row["currency"],
                        row["price"],
                        row["cny_price"],
                        row["market_value_cny"],
                        row["dedup_key"],
                        row["asset_name"],
                        row["avg_cost"],
                        row["contract_multiplier"],
                        row["source"],
                        row["remark"],
                        import_ts,
                        import_ts,
                    ),
                )

            # 6. Insert optional transactions_archive
            for row in normalized["transactions"]:
                conn.execute(
                    """
                    INSERT INTO transactions_archive(
                        record_id, request_id, dedup_key, tx_date, tx_type,
                        asset_id, account, quantity, price, currency,
                        asset_name, asset_type, market, amount, fee, remark
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["record_id"],
                        row["request_id"],
                        row["dedup_key"],
                        row["tx_date"],
                        row["tx_type"],
                        row["asset_id"],
                        row["account"],
                        row["quantity"],
                        row["price"],
                        row["currency"],
                        row["asset_name"],
                        row["asset_type"],
                        row["market"],
                        row["amount"],
                        row["fee"],
                        row["remark"],
                    ),
                )

            # 7. Write import manifest into db_meta while keeping write_seq='0' (v7 §6.3(1))
            import_manifest = {
                "imported_at_utc": import_ts,
                "source_mode": source_mode,
                "row_counts": row_counts,
                "table_digests": table_digests,
                "pending_reconcile_count": parsed["pending_reconcile_count"],
            }
            conn.execute(
                """
                INSERT INTO db_meta(key, value, updated_at_utc)
                VALUES ('feishu_import_manifest', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (_canonical_json(import_manifest), import_ts),
            )
            pending_raw_sources = parsed.get("pending_cash_flow_raw_sources") or {}
            if pending_raw_sources:
                conn.execute(
                    """
                    INSERT INTO db_meta(key, value, updated_at_utc)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        _PENDING_IMPORT_RAW_META_KEY,
                        json.dumps(
                            pending_raw_sources,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        import_ts,
                    ),
                )
            conn.execute(
                """
                INSERT INTO db_meta(key, value, updated_at_utc)
                VALUES ('write_seq', '0', ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = '0',
                    updated_at_utc = excluded.updated_at_utc
                """,
                (import_ts,),
            )

        # Checkpoint & clean sidecars on staging DB before moving into place.
        chk_conn = sqlite3.connect(staging_path, timeout=10)
        try:
            chk_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            chk_conn.execute("PRAGMA journal_mode = DELETE")
        finally:
            chk_conn.close()
        for suffix in ("-wal", "-shm"):
            Path(f"{staging_path}{suffix}").unlink(missing_ok=True)
        os.chmod(staging_path, 0o600)
        _exclusive_publish_file(staging_path, resolved_target, conflict_code="TARGET_ALREADY_EXISTS")
    except Exception:
        staging_path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(f"{staging_path}{suffix}").unlink(missing_ok=True)
        raise

    # Independently reopen read-only to verify PRAGMA integrity_check, foreign_key_check, schema, write_seq=0.
    ro_check = verify_schema_readonly(resolved_target)
    if ro_check["write_seq"] != 0:
        raise MigrationError(
            f"imported SQLite write_seq expected 0, got {ro_check['write_seq']}",
            code="IMPORT_WRITE_SEQ_NONZERO",
        )

    return {
        "success": True,
        "dry_run": False,
        "applied": True,
        "source_mode": source_mode,
        "transactions_available": transactions_available,
        "target": str(resolved_target),
        "imported_at_utc": import_ts,
        "accounts": accounts_plan,
        "row_counts": row_counts,
        "table_digests": table_digests,
        "pending_reconcile_count": parsed["pending_reconcile_count"],
        "pending_reconcile_rows": parsed["pending_reconcile_rows"],
        "format_normalization_notes": parsed["format_normalization_notes"],
        "verification": ro_check,
    }


def _read_effects_snapshot(effects_db_path: Path, accounts: Optional[Sequence[str]] = None) -> Dict[tuple[str, str], List[Dict[str, Any]]]:
    """Read all effect chains from cash_flow_effects.sqlite3 read-only and verify digests."""
    conn = _open_readonly(effects_db_path)
    try:
        scope_sql = ""
        params: tuple = ()
        if accounts is not None:
            params = tuple(accounts)
            marks = ",".join("?" for _ in params)
            scope_sql = f"WHERE (effect_kind, record_id) IN (SELECT effect_kind, record_id FROM cash_flow_effects WHERE account IN ({marks}))"
        rows = conn.execute(
            f"""
            SELECT effect_id, effect_kind, hash_contract_version, record_id, version,
                   source_hash, source_json, state, mode, account, broker, currency,
                   signed_amount, flow_date, last_error
            FROM cash_flow_effects
            {scope_sql}
            ORDER BY effect_kind ASC, record_id ASC, version ASC
            """, params
        ).fetchall()
        chains: Dict[tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
        for row in rows:
            decoded = verify_effect_source_digest(
                effect_id=str(row["effect_id"]),
                hash_contract_version=str(row["hash_contract_version"] or ""),
                source_hash=str(row["source_hash"] or ""),
                source_json=str(row["source_json"]),
                row_columns={
                    "record_id": row["record_id"],
                    "account": row["account"],
                    "broker": row["broker"],
                    "currency": row["currency"],
                    "signed_amount": row["signed_amount"],
                    "flow_date": row["flow_date"],
                },
            )
            key = (str(row["effect_kind"]), str(row["record_id"]))
            chain = chains[key]
            if decoded.get("deleted") is True:
                if not chain:
                    raise MigrationError(
                        f"deleted effect {key} version {row['version']} has no predecessor",
                        code="EFFECT_CHAIN_CORRUPT",
                    )
                expected_prev = chain[-1]["source_hash"]
                actual_prev = decoded.get("previous_source_hash")
                if actual_prev != expected_prev:
                    raise MigrationError(
                        f"deleted effect {key} version {row['version']} previous_source_hash mismatch: "
                        f"expected={expected_prev}, actual={actual_prev!r}",
                        code="EFFECT_CHAIN_CORRUPT",
                    )
            chain.append({
                "effect_id": str(row["effect_id"]),
                "effect_kind": str(row["effect_kind"]),
                "record_id": str(row["record_id"]),
                "version": int(row["version"]),
                "state": str(row["state"]),
                "mode": str(row["mode"]),
                "source_hash": str(row["source_hash"]),
                "last_error": row["last_error"],
                "deleted": bool(decoded.get("deleted") is True),
                "previous_source_hash": decoded.get("previous_source_hash"),
            })
        for key, chain in chains.items():
            versions = [item["version"] for item in chain]
            if versions != list(range(1, len(chain) + 1)):
                raise MigrationError(
                    f"non-contiguous version chain for {key}: {versions}",
                    code="EFFECT_CHAIN_CORRUPT",
                )
        return dict(chains)
    finally:
        conn.close()


def _copy_workflow_state_to_isolated_dir(
    dest_dir: Path,
    *,
    effects_db_path: Optional[Path],
    operation_db_path: Optional[Path],
    data_dir: Optional[Path],
) -> tuple[Optional[Path], Optional[Path]]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_effects: Optional[Path] = None
    dest_op: Optional[Path] = None
    if effects_db_path is not None and effects_db_path.is_file():
        dest_effects = dest_dir / "cash_flow_effects.sqlite3"
        _sqlite_backup_file(effects_db_path, dest_effects)
    if operation_db_path is not None and operation_db_path.is_file():
        dest_op = dest_dir / "pm_operation_state.sqlite3"
        _sqlite_backup_file(operation_db_path, dest_op)
    if data_dir is not None and data_dir.is_dir():
        for subdir in ("futu_sync_receipts", "nav_valuation_evidence", "quality"):
            src_sub = data_dir / subdir
            if src_sub.is_dir():
                shutil.copytree(src_sub, dest_dir / subdir)
        comp = data_dir / "compensation_tasks.jsonl"
        if comp.is_file():
            shutil.copy2(comp, dest_dir / "compensation_tasks.jsonl")
    return dest_effects, dest_op


def _evaluate_foreign_fx_confirmations_detailed(
    storage: Any,
    operation_store: Optional[OperationStateStore],
    accounts: Optional[Sequence[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    raw_rows = (storage.get_raw_cash_flows(require_complete=True) if accounts is None else
                [r for account in accounts for r in storage.get_raw_cash_flows(account=account, require_complete=True)])
    results: Dict[str, Dict[str, Any]] = {}
    foreign_count = 0
    incomplete = []
    for raw in sorted(raw_rows, key=lambda r: r.record_id):
        if str(raw.raw_fields.get("currency") or "").strip().upper() == "CNY":
            continue
        foreign_count += 1
        completed, _issues = CompletedCashFlowFacts.validate(raw)
        if completed is None:
            incomplete.append(raw.record_id)
            continue
        latest_conf = (
            operation_store.latest_fx_confirmation(completed.record_id)
            if operation_store is not None
            else None
        )
        row_dict = {
            "record_id": completed.record_id,
            "flow_date": completed.flow_date.isoformat(),
            "generated_fingerprint": cash_flow_generated_fingerprint(completed),
            "exchange_rate": completed.exchange_rate,
            "cny_amount": completed.cny_amount,
        }
        results[completed.record_id] = evaluate_cash_flow_fx_confirmation(row_dict, latest_conf)
    invalid = [item for item in results.values() if not item.get("valid")]
    return {
        "source_foreign_count": foreign_count,
        "complete_foreign_count": len(results),
        "incomplete_foreign_record_ids": incomplete,
        "checked_count": len(results), "evaluations": results,
        "valid_count": len(results) - len(invalid), "invalid_count": len(invalid),
        "invalid_reasons": invalid,
    }


def _evaluate_foreign_fx_confirmations(storage, operation_store):
    return _evaluate_foreign_fx_confirmations_detailed(storage, operation_store)["evaluations"]


def _foreign_fx_coverage(detail, diffs):
    if diffs:
        status = "parity_mismatch"
    elif detail["source_foreign_count"] == 0:
        status = "uncovered_zero_foreign_cash_flows"
    elif (not detail["incomplete_foreign_record_ids"] and detail["invalid_count"] == 0
          and detail["valid_count"] == detail["source_foreign_count"]):
        status = "covered_valid"
    else:
        status = "unverified_invalid_confirmations"
    return {**detail, "status": status, "covered": status == "covered_valid"}


def _count_fx_confirmations(op_db_path: Optional[Path], record_ids: Optional[Sequence[str]] = None) -> int:
    if op_db_path is None or not op_db_path.is_file():
        return 0
    conn = _open_readonly(op_db_path)
    try:
        if record_ids is None:
            return int(conn.execute("SELECT COUNT(*) FROM cash_flow_fx_confirmations").fetchone()[0])
        return sum(int(conn.execute("SELECT COUNT(*) FROM cash_flow_fx_confirmations WHERE record_id = ?", (rid,)).fetchone()[0])
                   for rid in set(record_ids))
    finally:
        conn.close()


def _clone_isolated_seed_dir(seed_dir: Path, dest_dir: Path) -> tuple[Optional[Path], Optional[Path]]:
    """Clone an already-captured consistent workflow seed directory for one backend run."""
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    shutil.copytree(seed_dir, dest_dir)
    for db_name in ("portfolio.sqlite3", "cash_flow_effects.sqlite3", "pm_operation_state.sqlite3"):
        candidate = dest_dir / db_name
        if candidate.is_file():
            os.chmod(candidate, 0o600)
    eff = dest_dir / "cash_flow_effects.sqlite3"
    op = dest_dir / "pm_operation_state.sqlite3"
    return (eff if eff.is_file() else None), (op if op.is_file() else None)


def _validate_isolated_shadow_output_path(
    out_path_raw: Path | str,
    *,
    resolved_effects: Path,
    resolved_op: Optional[Path],
    resolved_sqlite: Path,
    resolved_data: Optional[Path],
) -> Path:
    """Fail-closed validation guaranteeing shadow output can never alias or overwrite live DBs."""
    raw_out = Path(out_path_raw).expanduser()
    if not raw_out.is_absolute():
        raw_out = Path.cwd() / raw_out
    norm_out = raw_out.resolve()

    forbidden_paths: List[Path] = [
        resolved_effects.resolve(),
        resolved_sqlite.resolve(),
        config.get_sqlite_db_path().resolve(),
        CashFlowEffectStore.resolve_db_path().resolve(),
        OperationStateStore.resolve_db_path().resolve(),
    ]
    if resolved_op is not None:
        forbidden_paths.append(resolved_op.resolve())
    if resolved_data is not None:
        for live_name in LIVE_TARGET_TRACKED_FILES:
            forbidden_paths.append((resolved_data / live_name).resolve())

    for forbidden in forbidden_paths:
        if norm_out == forbidden:
            raise MigrationError(
                f"shadow output path must not alias live/target database path: {raw_out} -> {forbidden}",
                code="SHADOW_OUTPUT_PATH_CONFLICT",
                details={"out_path": str(raw_out), "resolved_out_path": str(norm_out), "conflict": str(forbidden)},
            )
        if raw_out.exists() and forbidden.exists():
            try:
                if os.path.samefile(raw_out, forbidden):
                    raise MigrationError(
                        f"shadow output path references same file as live/target database: {raw_out}",
                        code="SHADOW_OUTPUT_PATH_CONFLICT",
                        details={"out_path": str(raw_out), "conflict": str(forbidden)},
                    )
            except OSError:
                pass

    if resolved_data is not None:
        norm_data = resolved_data.resolve()
        if norm_out == norm_data or norm_data in norm_out.parents:
            raise MigrationError(
                f"shadow output path must be isolated outside live data_dir ({norm_data}): {raw_out}",
                code="SHADOW_OUTPUT_PATH_CONFLICT",
                details={"out_path": str(raw_out), "data_dir": str(norm_data)},
            )

    if raw_out.is_symlink() or raw_out.exists() or norm_out.exists():
        raise MigrationError(
            f"shadow output path must be a brand-new path and already exists: {raw_out}",
            code="SHADOW_OUTPUT_ALREADY_EXISTS",
            details={"out_path": str(raw_out), "resolved_out_path": str(norm_out)},
        )

    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{norm_out}{suffix}")
        if sidecar.is_symlink() or sidecar.exists():
            raise MigrationError(
                f"shadow output sidecar already exists: {sidecar}",
                code="SHADOW_OUTPUT_ALREADY_EXISTS",
                details={"sidecar": str(sidecar)},
            )

    return norm_out


def _forbid_futu_provider(account: str) -> Any:
    raise MigrationError(
        f"isolated parity run must never instantiate live Futu OpenD provider for account={account}",
        code="REAL_PROVIDER_FORBIDDEN_IN_PARITY",
    )


def _effects_chains_digest(
    chains: Mapping[tuple[str, str], List[Dict[str, Any]]],
    *,
    include_effect_id: bool = True,
) -> str:
    """Deterministic SHA-256 over ordered effect chains (tuple keys converted to JSON-safe list)."""
    fields = (
        ("effect_id", "version", "state", "mode", "source_hash", "last_error", "deleted", "previous_source_hash")
        if include_effect_id
        else ("version", "state", "mode", "source_hash", "last_error", "deleted", "previous_source_hash")
    )
    payload = [
        {
            "effect_kind": key[0],
            "record_id": key[1],
            "chain": [{f: item.get(f) for f in fields} for item in chains[key]],
        }
        for key in sorted(chains.keys())
    ]
    return _sha256_canonical(payload)


def _compute_portfolio_effects_input_digests(sqlite_path: Path) -> Dict[str, str]:
    """Read-only fingerprint of portfolio.sqlite3 identity, import manifest, cash flows, and cash holdings."""
    conn = _open_readonly(sqlite_path)
    try:
        meta_rows = {
            str(r["key"]): str(r["value"])
            for r in conn.execute("SELECT key, value FROM db_meta").fetchall()
        }
        portfolio_db_id = str(meta_rows.get("database_id") or "").strip()
        import_manifest_raw = meta_rows.get("feishu_import_manifest")
        import_manifest_sha = (
            hashlib.sha256(import_manifest_raw.encode("utf-8")).hexdigest()
            if import_manifest_raw is not None
            else ""
        )
        pending_raw_meta = meta_rows.get(_PENDING_IMPORT_RAW_META_KEY) or ""
        cf_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT record_id, flow_date, account, broker, amount, currency,
                       flow_type, exchange_rate, cny_amount, dedup_key, source,
                       remark, source_updated_at
                FROM cash_flow
                ORDER BY record_id ASC
                """
            ).fetchall()
        ]
        if any(r["name"] == "source_updated_at_raw_json" for r in conn.execute("PRAGMA table_info(cash_flow)")):
            raw_timestamps = {r["record_id"]: r["source_updated_at_raw_json"]
                              for r in conn.execute("SELECT record_id, source_updated_at_raw_json FROM cash_flow")}
            for row in cf_rows:
                row["source_updated_at_raw_json"] = raw_timestamps[row["record_id"]]
        cash_holdings_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT record_id, account, broker, asset_id, asset_name, asset_type,
                       quantity, currency
                FROM holdings
                WHERE asset_id IN ('CNY-CASH', 'USD-CASH', 'HKD-CASH')
                   OR LOWER(asset_type) = 'cash'
                ORDER BY record_id ASC
                """
            ).fetchall()
        ]
        return {
            "portfolio_database_id": portfolio_db_id,
            "import_manifest_sha256": import_manifest_sha,
            "cash_flow_digest": _sha256_canonical({
                "cash_flow": cf_rows,
                "pending_raw_meta": pending_raw_meta,
            }),
            "holdings_cash_digest": _sha256_canonical(cash_holdings_rows),
        }
    finally:
        conn.close()


def _sqlite_account_ids(path: Path) -> list[str]:
    conn = _open_readonly(path)
    try:
        return [str(r[0]) for r in conn.execute("SELECT account_id FROM accounts ORDER BY account_id")]
    finally:
        conn.close()


class _ScopedParityStorage:
    """Business read view for L2 only; the complete backing storage is never altered."""

    def __init__(self, storage: Any, accounts: Sequence[str]) -> None:
        self._base = storage
        self._accounts = list(accounts)

    def list_account_sources(self, **kwargs: Any) -> Any:
        from src.storage.protocol import AccountSourcesDiscovery, validate_account_sources_discovery

        discover = self._base.list_account_sources
        implementation = getattr(discover, "__func__", None)
        # Run discovery through the read view so unscoped holdings reads are scoped too.
        raw = implementation(self, **kwargs) if implementation is not None else discover(**kwargs)
        sources, warnings = validate_account_sources_discovery(raw)
        return AccountSourcesDiscovery(
            sources={k: [a for a in values if a in self._accounts] for k, values in sources.items()},
            warnings=warnings,
        )

    def get_raw_holdings(self, *, account: Any = None, **kwargs: Any) -> Any:
        if account is not None:
            return self._base.get_raw_holdings(account=account, **kwargs)
        # Unknown-account records retain the existing global orphan protection.
        from src.storage.protocol import iter_account_values

        return [r for r in self._base.get_raw_holdings(**kwargs)
                if not list(iter_account_values(r.raw_fields.get("account")))
                or set(iter_account_values(r.raw_fields.get("account"))) & set(self._accounts)]

    def get_raw_cash_flows(self, *, account: Any = None, **kwargs: Any) -> Any:
        if account is not None:
            return self._base.get_raw_cash_flows(account=account, **kwargs)
        return [r for acc in self._accounts for r in self._base.get_raw_cash_flows(account=acc, **kwargs)]

    def get_holdings(self, account: Any = None, **kwargs: Any) -> Any:
        if account is not None:
            return self._base.get_holdings(account=account, **kwargs)
        return [h for acc in self._accounts for h in self._base.get_holdings(account=acc, **kwargs)]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


class _ShadowScanInputStorage:
    """Limit one parity scan's authoritative input without changing normal scanners."""

    def __init__(self, storage: Any, flows: Sequence[Any]) -> None:
        self._base = storage
        self._flows = list(flows)

    def get_raw_cash_flows(self) -> list[Any]:
        return list(self._flows)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


def _shadow_scan_inputs(storage: Any, seed_effects: Path,
                        accounts: Sequence[str]) -> Dict[str, list[Any]]:
    """Retain affected identities; refuse unresolved moves across the business boundary."""
    from src.app.account_service import normalize_accounts

    conn = _open_readonly(seed_effects)
    try:
        owners = {str(row["record_id"]): str(row["account"] or "") for row in conn.execute(
            """SELECT e.record_id, e.account FROM cash_flow_effects e
               WHERE e.effect_kind = 'cash_flow' AND e.version = (
                   SELECT MAX(p.version) FROM cash_flow_effects p
                   WHERE p.effect_kind = e.effect_kind AND p.record_id = e.record_id)"""
        )}
    finally:
        conn.close()
    selected = set(accounts)
    inputs: Dict[str, list[Any]] = {account: [] for account in accounts}
    # A complete raw identity read distinguishes a genuine deletion from a move out.
    for raw in storage.get_raw_cash_flows(require_complete=True):
        current = set(normalize_accounts(raw.raw_fields.get("account")) or [])
        previous = owners.get(raw.record_id)
        affected = (current | {previous}) & selected
        if not affected:
            continue
        if (raw.record_id in owners and previous not in selected) or current - selected or len(current) != 1:
            raise MigrationError(
                "cash-flow identity crossed the selected shadow account boundary; "
                "resolve the migration explicitly before proving selected-account parity",
                code="SHADOW_ACCOUNT_BOUNDARY_CHANGE",
                details={"record_id": raw.record_id, "previous_account": previous,
                         "current_accounts": sorted(current), "affected_accounts": sorted(affected)},
            )
        for account in affected:
            inputs[account].append(raw)
    return inputs


def run_shadow_workflow_parity(
    *,
    feishu_storage: Any,
    sqlite_path: Path | str,
    effects_db_path: Optional[Path | str] = None,
    operation_db_path: Optional[Path | str] = None,
    data_dir: Optional[Path | str] = None,
    calendar: Optional[BusinessCalendarService] = None,
    accounts: Optional[Sequence[str]] = None,
    _l2_pending: bool = False,
    out_sqlite_shadow_effects_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Phase 1(3): Same-starting-point isolated dual-backend shadow scan & FX confirmation parity."""
    target_accounts = resolve_nav_accounts(accounts)
    if feishu_storage is None:
        raise MigrationError(
            "run_shadow_workflow_parity requires an explicit feishu_storage instance",
            code="FEISHU_STORAGE_REQUIRED",
        )
    resolved_sqlite = Path(sqlite_path).expanduser().resolve()
    if not resolved_sqlite.is_file():
        raise MigrationError(
            f"staged portfolio.sqlite3 not found for shadow parity: {resolved_sqlite}",
            code="MISSING_SQLITE_DB",
        )
    resolved_data, resolved_effects, resolved_op = _resolve_local_workflow_paths(
        data_dir=data_dir,
        effects_db_path=effects_db_path,
        operation_db_path=operation_db_path,
    )
    if resolved_effects is None or not resolved_effects.is_file():
        raise MigrationError(
            f"cash_flow_effects.sqlite3 is required for shadow workflow parity: {resolved_effects}",
            code="MISSING_EFFECTS_DB",
        )
    if resolved_op is None or not resolved_op.is_file():
        raise MigrationError(
            f"pm_operation_state.sqlite3 is required for shadow workflow parity: {resolved_op}",
            code="MISSING_OPERATION_DB",
        )

    validated_shadow_out: Optional[Path] = None
    if out_sqlite_shadow_effects_path is not None:
        validated_shadow_out = _validate_isolated_shadow_output_path(
            out_sqlite_shadow_effects_path,
            resolved_effects=resolved_effects,
            resolved_op=resolved_op,
            resolved_sqlite=resolved_sqlite,
            resolved_data=resolved_data,
        )

    with tempfile.TemporaryDirectory(prefix="pm_shadow_parity_") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        # Capture ONE consistent seed copy first, then branch identical copies to both backends.
        seed_dir = tmp_root / "seed"
        seed_eff_path, seed_op_path = _copy_workflow_state_to_isolated_dir(
            seed_dir,
            effects_db_path=resolved_effects,
            operation_db_path=resolved_op,
            data_dir=resolved_data,
        )
        assert seed_eff_path is not None and seed_op_path is not None
        seed_sqlite_path = seed_dir / "portfolio.sqlite3"
        _sqlite_backup_file(resolved_sqlite, seed_sqlite_path)

        pre_scan_chains = _read_effects_snapshot(seed_eff_path, target_accounts)
        fx_record_ids = {r.record_id for acc in target_accounts
                         for r in feishu_storage.get_raw_cash_flows(account=acc, require_complete=True)}
        fx_record_ids.update(key[1] for key in pre_scan_chains if key[0] == "cash_flow")
        pre_fx_count = _count_fx_confirmations(seed_op_path, fx_record_ids)
        global_fx_seed_count = _count_fx_confirmations(seed_op_path)
        seed_portfolio_digests = _compute_portfolio_effects_input_digests(seed_sqlite_path)
        eff_meta_conn = _open_readonly(seed_eff_path)
        try:
            effects_meta = verify_effects_schema_readonly(eff_meta_conn, label="cash_flow_effects.sqlite3")
            effects_cutover_date = effects_meta["cutover_date"]
            seed_effects_db_id = str(effects_meta["database_id"])
        finally:
            eff_meta_conn.close()

        feishu_dir = tmp_root / "feishu_iso"
        sqlite_dir = tmp_root / "sqlite_iso"
        feishu_eff_path, feishu_op_path = _clone_isolated_seed_dir(seed_dir, feishu_dir)
        sqlite_eff_path, sqlite_op_path = _clone_isolated_seed_dir(seed_dir, sqlite_dir)
        assert feishu_eff_path is not None and sqlite_eff_path is not None
        assert feishu_op_path is not None and sqlite_op_path is not None
        sqlite_copy = sqlite_dir / "portfolio.sqlite3"

        frozen_calendar = _freeze_parity_calendar(calendar)

        with _isolated_data_dir_env(
            feishu_dir,
            effects_db_path=feishu_eff_path,
            cutover_date=effects_cutover_date,
            storage_backend="feishu",
        ):
            feishu_store = CashFlowEffectStore(feishu_eff_path, data_dir=feishu_dir)
            scan_inputs = _shadow_scan_inputs(feishu_storage, seed_eff_path, target_accounts)
            scans = [CashFlowEffectService(
                storage=_ShadowScanInputStorage(feishu_storage, scan_inputs[acc]),
                store=feishu_store,
                calendar=frozen_calendar,
                futu_provider_factory=_forbid_futu_provider,
            ).scan(account=acc, enqueue_receipts=False) for acc in target_accounts]
            feishu_scan = {key: sum(scan.get(key, 0) or 0 for scan in scans)
                    for key in ("added", "changed", "deleted", "blocked")}
            feishu_op_store = OperationStateStore(feishu_op_path, read_only=True, data_dir=feishu_dir)
            feishu_fx_detail = _evaluate_foreign_fx_confirmations_detailed(feishu_storage, feishu_op_store, target_accounts)
            feishu_fx_eval = feishu_fx_detail["evaluations"]
            post_fx_count_feishu = _count_fx_confirmations(feishu_op_path, fx_record_ids)

        with _isolated_data_dir_env(
            sqlite_dir,
            sqlite_path=sqlite_copy,
            effects_db_path=sqlite_eff_path,
            cutover_date=effects_cutover_date,
            storage_backend="sqlite",
        ):
            sqlite_storage = SqliteStorage(db_path=sqlite_copy, data_dir=sqlite_dir)
            sqlite_store = CashFlowEffectStore(sqlite_eff_path, data_dir=sqlite_dir)
            scan_inputs = _shadow_scan_inputs(sqlite_storage, seed_eff_path, target_accounts)
            scans = [CashFlowEffectService(
                storage=_ShadowScanInputStorage(sqlite_storage, scan_inputs[acc]),
                store=sqlite_store,
                calendar=frozen_calendar,
                futu_provider_factory=_forbid_futu_provider,
            ).scan(account=acc, enqueue_receipts=False) for acc in target_accounts]
            sqlite_scan = {key: sum(scan.get(key, 0) or 0 for scan in scans)
                    for key in ("added", "changed", "deleted", "blocked")}
            sqlite_op_store = OperationStateStore(sqlite_op_path, read_only=True, data_dir=sqlite_dir)
            sqlite_fx_detail = _evaluate_foreign_fx_confirmations_detailed(sqlite_storage, sqlite_op_store, target_accounts)
            sqlite_fx_eval = sqlite_fx_detail["evaluations"]

        feishu_chains = _read_effects_snapshot(feishu_eff_path, target_accounts)
        sqlite_chains = _read_effects_snapshot(sqlite_eff_path, target_accounts)
        post_fx_count_sqlite = _count_fx_confirmations(sqlite_op_path, fx_record_ids)
        global_fx_counts = {"seed": global_fx_seed_count,
                            "feishu": _count_fx_confirmations(feishu_op_path),
                            "sqlite": _count_fx_confirmations(sqlite_op_path)}

        # Compare Feishu vs SQLite shadow chains per (effect_kind, record_id)
        effect_diffs: List[Dict[str, Any]] = []
        all_keys = sorted(set(feishu_chains) | set(sqlite_chains))
        compare_fields = ("version", "state", "mode", "source_hash", "last_error")
        for key in all_keys:
            f_chain = feishu_chains.get(key)
            s_chain = sqlite_chains.get(key)
            if f_chain is None or s_chain is None:
                effect_diffs.append({
                    "effect_kind": key[0],
                    "record_id": key[1],
                    "reason": "missing_on_one_backend",
                    "feishu_versions": len(f_chain) if f_chain else 0,
                    "sqlite_versions": len(s_chain) if s_chain else 0,
                })
                continue
            f_proj = [{fld: item[fld] for fld in compare_fields} for item in f_chain]
            s_proj = [{fld: item[fld] for fld in compare_fields} for item in s_chain]
            if f_proj != s_proj:
                effect_diffs.append({
                    "effect_kind": key[0],
                    "record_id": key[1],
                    "reason": "chain_mismatch",
                    "feishu": f_proj,
                    "sqlite": s_proj,
                })

        # Identify newly discovered / changed effects vs pre-scan baseline
        new_or_changed_vs_baseline: List[Dict[str, Any]] = []
        for key in sorted(sqlite_chains):
            pre = pre_scan_chains.get(key)
            post = sqlite_chains[key]
            if pre is None:
                new_or_changed_vs_baseline.append({
                    "effect_kind": key[0],
                    "record_id": key[1],
                    "change": "added",
                    "new_version": post[-1]["version"],
                    "new_state": post[-1]["state"],
                    "deleted": post[-1]["deleted"],
                })
            elif (
                len(post) != len(pre)
                or post[-1]["state"] != pre[-1]["state"]
                or post[-1]["source_hash"] != pre[-1]["source_hash"]
            ):
                new_or_changed_vs_baseline.append({
                    "effect_kind": key[0],
                    "record_id": key[1],
                    "change": "updated",
                    "before_version": pre[-1]["version"],
                    "after_version": post[-1]["version"],
                    "before_state": pre[-1]["state"],
                    "after_state": post[-1]["state"],
                    "deleted": post[-1]["deleted"],
                })

        # Compare FX confirmation evaluations on foreign cash flows
        fx_diffs: List[Dict[str, Any]] = []
        for backend in ("feishu", "sqlite"):
            if global_fx_counts[backend] != global_fx_counts["seed"]:
                fx_diffs.append({"reason": f"{backend}_global_historical_fx_confirmation_count_changed",
                                 "before": global_fx_counts["seed"], "after": global_fx_counts[backend]})
        if feishu_fx_detail != sqlite_fx_detail:
            fx_diffs.append({"reason": "foreign_fx_coverage_mismatch"})
        if post_fx_count_feishu != pre_fx_count:
            fx_diffs.append({"reason": "feishu_historical_fx_confirmation_count_changed",
                             "before": pre_fx_count, "after": post_fx_count_feishu})
        if post_fx_count_sqlite != pre_fx_count:
            fx_diffs.append({
                "reason": "historical_fx_confirmation_count_changed",
                "before": pre_fx_count,
                "after": post_fx_count_sqlite,
            })
        for rec_id in sorted(set(feishu_fx_eval) | set(sqlite_fx_eval)):
            if feishu_fx_eval.get(rec_id) != sqlite_fx_eval.get(rec_id):
                fx_diffs.append({
                    "record_id": rec_id,
                    "feishu": feishu_fx_eval.get(rec_id),
                    "sqlite": sqlite_fx_eval.get(rec_id),
                })

        ok = len(effect_diffs) == 0 and len(fx_diffs) == 0

        published_shadow_path: Optional[str] = None
        if validated_shadow_out is not None and ok:
            binding_payload = {
                "binding_version": SHADOW_BINDING_VERSION,
                "business_accounts": target_accounts,
                "complete_account_scope": not _l2_pending and set(target_accounts) == set(_sqlite_account_ids(resolved_sqlite)),
                "l2_verification_pending": _l2_pending,
                "portfolio_database_id": seed_portfolio_digests["portfolio_database_id"],
                "import_manifest_sha256": seed_portfolio_digests["import_manifest_sha256"],
                "cash_flow_digest": seed_portfolio_digests["cash_flow_digest"],
                "holdings_cash_digest": seed_portfolio_digests["holdings_cash_digest"],
                "effects_database_id": seed_effects_db_id,
                "shadow_chains_digest": _effects_chains_digest(_read_effects_snapshot(sqlite_eff_path)),
            }
            binding_json = _canonical_json(binding_payload)
            binding_sha = hashlib.sha256(binding_json.encode("utf-8")).hexdigest()
            binding_ts = utc_now_iso()
            bind_conn = sqlite3.connect(sqlite_eff_path, timeout=10)
            try:
                bind_conn.executemany(
                    "INSERT INTO effect_meta(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    [
                        ("shadow_scan_binding_version", SHADOW_BINDING_VERSION, binding_ts),
                        ("shadow_binding_json", binding_json, binding_ts),
                        ("shadow_binding_sha256", binding_sha, binding_ts),
                    ],
                )
                bind_conn.commit()
            finally:
                bind_conn.close()

            validated_shadow_out.parent.mkdir(parents=True, exist_ok=True)
            stage_fd, stage_name = tempfile.mkstemp(
                prefix=f".{validated_shadow_out.name}.shadow-",
                suffix=".sqlite3",
                dir=str(validated_shadow_out.parent),
            )
            os.close(stage_fd)
            stage_out = Path(stage_name)
            stage_out.unlink(missing_ok=True)
            try:
                _sqlite_backup_file(sqlite_eff_path, stage_out)
                stage_ro = _open_readonly(stage_out)
                try:
                    _verify_sqlite_pragmas(stage_ro, "shadow_effects.sqlite3")
                    verify_effects_schema_readonly(stage_ro, label="shadow_effects.sqlite3")
                finally:
                    stage_ro.close()
                _read_effects_snapshot(stage_out)
                _exclusive_publish_file(
                    stage_out,
                    validated_shadow_out,
                    conflict_code="SHADOW_OUTPUT_ALREADY_EXISTS",
                )
                published_shadow_path = str(validated_shadow_out)
            except Exception:
                stage_out.unlink(missing_ok=True)
                for suffix in ("-wal", "-shm"):
                    Path(f"{stage_out}{suffix}").unlink(missing_ok=True)
                raise

    return {
        "success": ok,
        "ok": ok,
        "shadow_effects_path": published_shadow_path,
        "accounts": target_accounts,
        "complete_business_scope": set(target_accounts) == set(nav_accounts()),
        "effect_chain_count": len(all_keys),
        "effect_diff_count": len(effect_diffs),
        "effect_diffs": effect_diffs,
        "new_or_changed_vs_baseline_count": len(new_or_changed_vs_baseline),
        "new_or_changed_vs_baseline": new_or_changed_vs_baseline,
        "historical_fx_confirmation_count": post_fx_count_sqlite,
        "global_historical_fx_confirmation_counts": global_fx_counts,
        "foreign_cash_flow_checked_count": len(sqlite_fx_eval),
        "fx_confirmation_coverage": _foreign_fx_coverage(sqlite_fx_detail, fx_diffs),
        "fx_diff_count": len(fx_diffs),
        "fx_diffs": fx_diffs,
        "feishu_scan_summary": {
            "added": feishu_scan.get("added"),
            "changed": feishu_scan.get("changed"),
            "deleted": feishu_scan.get("deleted"),
            "blocked": feishu_scan.get("blocked"),
        },
        "sqlite_scan_summary": {
            "added": sqlite_scan.get("added"),
            "changed": sqlite_scan.get("changed"),
            "deleted": sqlite_scan.get("deleted"),
            "blocked": sqlite_scan.get("blocked"),
        },
    }


# ==============================================================================
# Phase 2: L1 Static Data Parity & L2 Business / 13-Route OM HTTP Parity
# ==============================================================================


def _sqlite_canonical_decimal(raw_value: Any, *, field_name: str) -> str:
    """Strictly parse a stored SQLite numeric TEXT column without comma stripping."""
    return canonical_holding_number(
        _parse_feishu_decimal(raw_value, field_name=field_name, allow_thousands_commas=False)
    )


def _read_sqlite_normalized_tables(sqlite_path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Read SQLite primary tables strictly read-only into canonical L1 comparison shape."""
    conn = _open_readonly(sqlite_path)
    try:
        out: Dict[str, List[Dict[str, Any]]] = {}

        # holdings
        h_rows = conn.execute("SELECT * FROM holdings ORDER BY record_id ASC").fetchall()
        out["holdings"] = [
            {
                "record_id": str(r["record_id"]),
                "account": str(r["account"]),
                "broker": str(r["broker"]),
                "asset_id": str(r["asset_id"]),
                "asset_name": str(r["asset_name"]),
                "asset_type": str(r["asset_type"]),
                "quantity": _sqlite_canonical_decimal(r["quantity"], field_name="quantity"),
                "avg_cost": (
                    _sqlite_canonical_decimal(r["avg_cost"], field_name="avg_cost")
                    if r["avg_cost"] not in (None, "")
                    else None
                ),
                "contract_multiplier": (
                    int(r["contract_multiplier"]) if r["contract_multiplier"] is not None else None
                ),
                "currency": str(r["currency"]),
                "asset_class": r["asset_class"],
                "industry": r["industry"],
                "tag_json": json.dumps(
                    _parse_tag_field(r["tag_json"]),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                "legacy_created_at": r["legacy_created_at"],
                "legacy_created_at_raw_json": r["legacy_created_at_raw_json"] if "legacy_created_at_raw_json" in r.keys() else None,
                "legacy_updated_at": r["legacy_updated_at"],
                "legacy_updated_at_raw_json": r["legacy_updated_at_raw_json"] if "legacy_updated_at_raw_json" in r.keys() else None,
            }
            for r in h_rows
        ]

        # cash_flow
        cf_rows = conn.execute("SELECT * FROM cash_flow ORDER BY record_id ASC").fetchall()
        out["cash_flow"] = [
            {
                "record_id": str(r["record_id"]),
                "flow_date": str(r["flow_date"]),
                "account": str(r["account"]),
                "broker": str(r["broker"]),
                "amount": _sqlite_canonical_decimal(r["amount"], field_name="amount"),
                "currency": str(r["currency"]),
                "flow_type": r["flow_type"],
                "exchange_rate": (
                    _sqlite_canonical_decimal(r["exchange_rate"], field_name="exchange_rate")
                    if r["exchange_rate"] not in (None, "")
                    else None
                ),
                "cny_amount": (
                    _sqlite_canonical_decimal(r["cny_amount"], field_name="cny_amount")
                    if r["cny_amount"] not in (None, "")
                    else None
                ),
                "dedup_key": r["dedup_key"],
                "source": r["source"],
                "remark": r["remark"],
                "source_updated_at": r["source_updated_at"],
                "source_updated_at_raw_json": r["source_updated_at_raw_json"] if "source_updated_at_raw_json" in r.keys() else None,
            }
            for r in cf_rows
        ]

        # nav_history
        nav_rows = conn.execute("SELECT * FROM nav_history ORDER BY record_id ASC").fetchall()
        nav_list: List[Dict[str, Any]] = []
        for r in nav_rows:
            details_obj = _parse_details_field(r["details_json"])
            details_norm = (
                _exact_json_canonical_text(details_obj)
                if details_obj is not None
                else None
            )
            entry: Dict[str, Any] = {
                "record_id": str(r["record_id"]),
                "account": str(r["account"]),
                "date": str(r["date"]),
                "details_json": details_norm,
                "source_updated_at": r["source_updated_at"],
                "source_updated_at_raw_json": r["source_updated_at_raw_json"] if "source_updated_at_raw_json" in r.keys() else None,
            }
            for col in _NAV_NUMERIC_COLUMNS:
                raw_v = r[col]
                entry[col] = (
                    _sqlite_canonical_decimal(raw_v, field_name=col)
                    if raw_v not in (None, "")
                    else None
                )
            nav_list.append(entry)
        out["nav_history"] = nav_list

        # holdings_snapshot
        snap_rows = conn.execute("SELECT * FROM holdings_snapshot ORDER BY record_id ASC").fetchall()
        out["holdings_snapshot"] = [
            {
                "record_id": str(r["record_id"]),
                "as_of": str(r["as_of"]),
                "account": str(r["account"]),
                "asset_id": str(r["asset_id"]),
                "broker": str(r["broker"]),
                "quantity": _sqlite_canonical_decimal(r["quantity"], field_name="quantity"),
                "currency": str(r["currency"]),
                "price": _sqlite_canonical_decimal(r["price"], field_name="price"),
                "cny_price": _sqlite_canonical_decimal(r["cny_price"], field_name="cny_price"),
                "market_value_cny": _sqlite_canonical_decimal(
                    r["market_value_cny"],
                    field_name="market_value_cny",
                ),
                "dedup_key": str(r["dedup_key"]),
                "asset_name": r["asset_name"],
                "avg_cost": (
                    _sqlite_canonical_decimal(r["avg_cost"], field_name="avg_cost")
                    if r["avg_cost"] not in (None, "")
                    else None
                ),
                "contract_multiplier": (
                    int(r["contract_multiplier"]) if r["contract_multiplier"] is not None else None
                ),
                "source": r["source"],
                "remark": r["remark"],
            }
            for r in snap_rows
        ]

        # transactions_archive
        tx_rows = conn.execute("SELECT * FROM transactions_archive ORDER BY record_id ASC").fetchall()
        out["transactions"] = [
            {
                "record_id": str(r["record_id"]),
                "request_id": str(r["request_id"]),
                "dedup_key": str(r["dedup_key"]),
                "tx_date": str(r["tx_date"]),
                "tx_type": str(r["tx_type"]),
                "asset_id": str(r["asset_id"]),
                "account": str(r["account"]),
                "quantity": _sqlite_canonical_decimal(r["quantity"], field_name="quantity"),
                "price": _sqlite_canonical_decimal(r["price"], field_name="price"),
                "currency": str(r["currency"]),
                "asset_name": r["asset_name"],
                "asset_type": r["asset_type"],
                "market": r["market"],
                "amount": (
                    _sqlite_canonical_decimal(r["amount"], field_name="amount")
                    if r["amount"] not in (None, "")
                    else None
                ),
                "fee": (
                    _sqlite_canonical_decimal(r["fee"], field_name="fee")
                    if r["fee"] not in (None, "")
                    else None
                ),
                "remark": r["remark"],
            }
            for r in tx_rows
        ]
        return out
    finally:
        conn.close()


def verify_l1_data_parity(
    *,
    sqlite_path: Path | str,
    feishu_storage: Any = None,
    from_export_dir: Optional[Path | str] = None,
    include_transactions: bool = True,
) -> Dict[str, Any]:
    """Phase 2 L1: Schema/FK/integrity + row count + PK + per-row canonical Decimal/JSON parity."""
    resolved_sqlite = Path(sqlite_path).expanduser().resolve()
    schema_check = verify_schema_readonly(resolved_sqlite)

    if from_export_dir is not None:
        raw_tables, _manifest = load_static_export(from_export_dir)
    else:
        if feishu_storage is None:
            from src.feishu_storage import FeishuStorage

            feishu_storage = FeishuStorage()
        raw_tables, _tx_avail = _fetch_feishu_raw_tables(
            feishu_storage,
            include_transactions=include_transactions,
        )

    parsed = _parse_and_audit_tables(raw_tables, data_dir=None, effects_db_path=None)
    if not parsed["ok"]:
        raise MigrationError(
            f"Feishu source failed validation during L1 parity check ({parsed['blocker_count']} blocker(s))",
            code="AUDIT_BLOCKED",
            details={"blockers": parsed["blockers"]},
        )

    feishu_norm = parsed["normalized_tables"]
    sqlite_norm = _read_sqlite_normalized_tables(resolved_sqlite)

    tables_to_check = list(CORE_FEISHU_TABLES)
    if include_transactions and (feishu_norm["transactions"] or sqlite_norm["transactions"]):
        tables_to_check.append("transactions")

    table_results: Dict[str, Dict[str, Any]] = {}
    total_row_diffs = 0

    for table in tables_to_check:
        f_by_id = {row["record_id"]: row for row in feishu_norm[table]}
        s_by_id = {row["record_id"]: row for row in sqlite_norm[table]}

        missing_in_sqlite = sorted(set(f_by_id) - set(s_by_id))
        extra_in_sqlite = sorted(set(s_by_id) - set(f_by_id))
        field_diffs: List[Dict[str, Any]] = []

        for rid in sorted(set(f_by_id) & set(s_by_id)):
            f_row = f_by_id[rid]
            s_row = s_by_id[rid]
            changed: Dict[str, Dict[str, Any]] = {}
            for col in sorted(set(f_row) | set(s_row)):
                if f_row.get(col) != s_row.get(col):
                    changed[col] = {"feishu": f_row.get(col), "sqlite": s_row.get(col)}
            if changed:
                field_diffs.append({"record_id": rid, "fields": changed})

        f_digest = _canonical_table_digest(table, feishu_norm[table])
        s_digest = _canonical_table_digest(table, sqlite_norm[table])
        table_diff_count = len(missing_in_sqlite) + len(extra_in_sqlite) + len(field_diffs)
        total_row_diffs += table_diff_count
        table_results[table] = {
            "ok": table_diff_count == 0 and f_digest == s_digest,
            "feishu_count": len(f_by_id),
            "sqlite_count": len(s_by_id),
            "missing_in_sqlite": missing_in_sqlite,
            "extra_in_sqlite": extra_in_sqlite,
            "field_diff_count": len(field_diffs),
            "field_diffs": field_diffs,
            "feishu_digest": f_digest,
            "sqlite_digest": s_digest,
        }

    ok = total_row_diffs == 0 and all(item["ok"] for item in table_results.values())
    return {
        "success": ok,
        "ok": ok,
        "schema_check": schema_check,
        "row_diff_count": total_row_diffs,
        "tables": table_results,
    }


_CLOCK_TIMESTAMP_KEYS = frozenset({
    "retrieved_at_utc",
    "generated_at",
    "observed_at_utc",
    "observed_at",
    "cache_expires_at_utc",
    "source_read_at_utc",
    "read_at_utc",
    "started_at",
    "completed_at",
    "synced_at_utc",
    "captured_at_utc",
    "computed_at_utc",
})
_BATCH_TIMESTAMP_KEYS = frozenset({
    "fetched_at",
    "fetched_at_utc",
    "source_read_at_utc",
})
_BATCH_CONTAINERS = frozenset({
    "quotes",
    "source_rows",
    "holdings",
})
_RANDOM_ID_KEYS = frozenset({
    "request_id",
    "run_id",
    "sync_run_id",
    "source_snapshot_id",
    "snapshot_id",
})


def _validate_iso_timestamp_str(value: str, *, field_path: str, issues: List[str]) -> bool:
    stripped = value.strip()
    if not stripped:
        issues.append(f"{field_path}: blank timestamp")
        return False
    try:
        datetime.fromisoformat(stripped.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _validate_non_futu_read_timestamps(payload: Any, *, issues: List[str]) -> None:
    """Verify source_rows[*].source_read_at_utc and holdings[*].source_read_at_utc match broker_inventory[account].read_at_utc."""
    if not isinstance(payload, dict):
        return
    scope = payload.get("scope")
    if not isinstance(scope, dict):
        return
    broker_inv = scope.get("broker_inventory")
    if not isinstance(broker_inv, dict):
        return
    account_status = payload.get("account_status")
    if isinstance(account_status, list):
        for item in account_status:
            if not isinstance(item, dict):
                continue
            acc = str(item.get("account") or "")
            rows = item.get("source_rows")
            inv = broker_inv.get(acc)
            if not isinstance(rows, list) or not isinstance(inv, dict):
                continue
            expected_read_at = inv.get("read_at_utc")
            for idx, row in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                row_ts = row.get("source_read_at_utc")
                if expected_read_at is not None and row_ts != expected_read_at:
                    issues.append(
                        f"$.account_status[{acc}].source_rows[{idx}].source_read_at_utc "
                        f"({row_ts!r}) disagrees with broker_inventory.read_at_utc ({expected_read_at!r})"
                    )
    holdings = payload.get("holdings")
    if isinstance(holdings, list):
        for idx, row in enumerate(holdings):
            if not isinstance(row, dict) or "source_read_at_utc" not in row:
                continue
            acc = str(row.get("account") or "")
            inv = broker_inv.get(acc)
            if not isinstance(inv, dict):
                continue
            expected_read_at = inv.get("read_at_utc")
            row_ts = row.get("source_read_at_utc")
            if expected_read_at is not None and row_ts != expected_read_at:
                issues.append(
                    f"$.holdings[{idx}].source_read_at_utc ({row_ts!r}) disagrees with "
                    f"broker_inventory[{acc}].read_at_utc ({expected_read_at!r})"
                )


def _validate_and_normalize_http_payload(
    payload: Any,
    *,
    backend_name: str,
    preserve_request_id: bool = False,
    path: str = "$",
    clock_issues: Optional[List[str]] = None,
    batch_ts_map: Optional[Dict[str, str]] = None,
) -> Any:
    """Normalize ONLY clock timestamps, random IDs, and backend_name in broker_inventory.source.

    Preserves exact ``source_rows`` order and validates intra-batch ``fetched_at`` /
    ``source_read_at_utc`` consistency so ordering or batch timestamp drift is never masked.
    """
    issues = clock_issues if clock_issues is not None else []
    if path == "$":
        _validate_non_futu_read_timestamps(payload, issues=issues)

    if isinstance(payload, dict):
        normalized: Dict[str, Any] = {}
        for key, value in payload.items():
            child_path = f"{path}.{key}"
            if key == "source" and ".broker_inventory." in child_path and isinstance(value, str):
                if value != backend_name:
                    issues.append(
                        f"{child_path}: expected backend provenance {backend_name!r}, got {value!r}"
                    )
                normalized[key] = "<BACKEND_NAME>"
            elif key in _BATCH_CONTAINERS and isinstance(value, list):
                # Preserve exact element order (never sort source_rows!) and verify batch timestamps.
                # Note: in multi-account $.holdings, source_read_at_utc is per-account (already
                # verified against broker_inventory[account].read_at_utc above), whereas fetched_at /
                # fetched_at_utc (and single-account source_rows.source_read_at_utc) must be uniform.
                container_ts_map: Dict[str, str] = {}
                batch_keys_for_container = (
                    ("fetched_at", "fetched_at_utc")
                    if key == "holdings"
                    else tuple(_BATCH_TIMESTAMP_KEYS)
                )
                seen_batch_values: Dict[str, set[str]] = defaultdict(set)
                for item in value:
                    if isinstance(item, dict):
                        for ts_key in batch_keys_for_container:
                            raw_ts = item.get(ts_key)
                            if isinstance(raw_ts, str) and raw_ts.strip():
                                seen_batch_values[ts_key].add(raw_ts.strip())
                for ts_key, vals in seen_batch_values.items():
                    if len(vals) > 1:
                        issues.append(
                            f"{child_path}: inconsistent {ts_key} values within same batch ({len(vals)} distinct)"
                        )
                normalized[key] = [
                    _validate_and_normalize_http_payload(
                        item,
                        backend_name=backend_name,
                        preserve_request_id=preserve_request_id,
                        path=f"{child_path}[{idx}]",
                        clock_issues=issues,
                        batch_ts_map=container_ts_map,
                    )
                    for idx, item in enumerate(value)
                ]
            elif key in _BATCH_TIMESTAMP_KEYS and isinstance(value, str):
                if not _validate_iso_timestamp_str(value, field_path=child_path, issues=issues):
                    normalized[key] = value
                elif batch_ts_map is not None and not (
                    key == "source_read_at_utc" and ".holdings[" in child_path
                ):
                    stripped = value.strip()
                    token = batch_ts_map.get(stripped)
                    if token is None:
                        token = f"<BATCH_TS:{len(batch_ts_map)}>"
                        batch_ts_map[stripped] = token
                    normalized[key] = token
                else:
                    normalized[key] = "<CLOCK_TS>"
            elif key in _CLOCK_TIMESTAMP_KEYS and isinstance(value, str):
                if not _validate_iso_timestamp_str(value, field_path=child_path, issues=issues):
                    # Preserve historical non-ISO record timestamps (e.g. YYYY/MM/DD) untouched!
                    normalized[key] = value
                else:
                    normalized[key] = "<CLOCK_TS>"
            elif key in _RANDOM_ID_KEYS and isinstance(value, str):
                if key == "request_id" and preserve_request_id:
                    normalized[key] = value
                elif not value.strip():
                    issues.append(f"{child_path}: blank random id")
                    normalized[key] = "<RANDOM_ID>"
                else:
                    normalized[key] = "<RANDOM_ID>"
            else:
                normalized[key] = _validate_and_normalize_http_payload(
                    value,
                    backend_name=backend_name,
                    preserve_request_id=preserve_request_id,
                    path=child_path,
                    clock_issues=issues,
                    batch_ts_map=batch_ts_map,
                )
        return normalized
    if isinstance(payload, list):
        return [
            _validate_and_normalize_http_payload(
                item,
                backend_name=backend_name,
                preserve_request_id=preserve_request_id,
                path=f"{path}[{idx}]",
                clock_issues=issues,
                batch_ts_map=batch_ts_map,
            )
            for idx, item in enumerate(payload)
        ]
    return payload


class _FrozenParityCalendar:
    """Freeze per-date calendar decisions across one parity / cutover run (closes R05).

    Ensures ``explain(day)`` queries the underlying calendar at most ONCE per date so both
    Feishu and SQLite evaluate the exact same business-day snapshot.
    """

    MARKETS = BusinessCalendarService.MARKETS

    def __init__(self, base: Any) -> None:
        self._base = base
        self._explain_cache: Dict[str, Dict[str, Any]] = {}

    @staticmethod
    def _coerce_day(value: Any) -> date:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value).strip()[:10])

    def explain(self, value: Any) -> Dict[str, Any]:
        day = self._coerce_day(value)
        key = day.isoformat()
        if key not in self._explain_cache:
            raw = self._base.explain(day)
            if not isinstance(raw, Mapping) or not isinstance(raw.get("business_day"), bool):
                raise RuntimeError(
                    f"invalid trading calendar explain payload for {key}: {raw!r}"
                )
            self._explain_cache[key] = copy.deepcopy(dict(raw))
        return copy.deepcopy(self._explain_cache[key])

    def is_business_day(self, value: Any) -> bool:
        return bool(self.explain(value)["business_day"])

    def previous_business_day(self, *, before: Optional[Any] = None) -> date:
        base_date = self._coerce_day(before) if before is not None else bj_today()
        candidate = base_date - timedelta(days=1)
        for _ in range(366):
            if self.is_business_day(candidate):
                return candidate
            candidate -= timedelta(days=1)
        raise ValueError("no business day found within one year before run date")

    def default_nav_date(self, *, run_date: Optional[Any] = None) -> date:
        base_date = self._coerce_day(run_date) if run_date is not None else bj_today()
        return self.previous_business_day(before=base_date)


def _freeze_parity_calendar(calendar: Optional[Any]) -> _FrozenParityCalendar:
    if isinstance(calendar, _FrozenParityCalendar):
        return calendar
    return _FrozenParityCalendar(calendar or BusinessCalendarService.from_config())


class _FrozenParityOptionCloseFetcher:
    """One L2 run's exact-contract history; failures never escape their request keys."""

    def __init__(self, base: Any = None) -> None:
        from src.app.nav_valuation_evidence_service import _fetch_opend_daily_closes

        self._base = base if base is not None else _fetch_opend_daily_closes
        self._rows: Dict[Any, Any] = {}
        self._failures: Dict[Any, Exception] = {}
        self._request_failures: Dict[Any, Exception] = {}

    def __call__(self, symbols: Sequence[str], fact_date: date, *,
                 require_exact_code: bool = False, **kwargs: Any) -> Dict[str, Any]:
        conditions = (fact_date.isoformat(), bool(require_exact_code),
                      _exact_json_canonical_text(kwargs))
        requested = sorted(set(symbols))
        request_key = (tuple(requested), conditions)
        # A later overlapping success must not change this request's first failure.
        if request_key in self._request_failures:
            raise copy.copy(self._request_failures[request_key])
        # Replay a known single-contract failure even when requested with other symbols.
        for symbol in requested:
            failure = self._failures.get(((symbol,), conditions))
            if failure is not None:
                self._request_failures[request_key] = failure
                raise copy.copy(failure)
        missing = [symbol for symbol in requested if (symbol, conditions) not in self._rows]
        if missing:
            batch_key = (tuple(missing), conditions)
            if batch_key in self._failures:
                self._request_failures[request_key] = self._failures[batch_key]
                raise copy.copy(self._failures[batch_key])
            try:
                rows = self._base(missing, fact_date, require_exact_code=require_exact_code, **kwargs)
            except Exception as exc:
                self._failures[batch_key] = copy.copy(exc)
                self._request_failures[request_key] = copy.copy(exc)
                raise
            for symbol in missing:
                # Absence is cached as absence; fetch_option_closes still raises its KeyError.
                self._rows[symbol, conditions] = copy.deepcopy(rows.get(symbol))
        return {symbol: copy.deepcopy(self._rows[symbol, conditions])
                for symbol in requested if self._rows[symbol, conditions] is not None}


class _FrozenParityPriceFetcher:
    """Share one frozen price + FX snapshot across both Feishu and SQLite L2 runs."""

    def __init__(self, base: Any) -> None:
        self._base = base
        self._fx_snapshot: Optional[tuple[Dict[str, Any], Dict[str, Any]]] = None
        self._quote_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        self.fx_service = self

    def fetch_exchange_rates_with_evidence(self, *args: Any, **kwargs: Any):
        if self._fx_snapshot is None:
            fx_target = getattr(self._base, "fx_service", self._base)
            fn = getattr(fx_target, "fetch_exchange_rates_with_evidence", None)
            if callable(fn):
                rates, evidence = fn(*args, **kwargs)
            else:
                rates = self._base.get_exchange_rates(*args, **kwargs)
                evidence = {
                    "observed_at_utc": utc_now_iso(),
                    "sources": {k: "frozen" for k in rates},
                    "cache_status": "fresh",
                    "is_stale": False,
                }
            self._fx_snapshot = (dict(rates), copy.deepcopy(evidence))
        return dict(self._fx_snapshot[0]), copy.deepcopy(self._fx_snapshot[1])

    def get_exchange_rates(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        rates, _evidence = self.fetch_exchange_rates_with_evidence(*args, **kwargs)
        return rates

    def fetch_batch(self, codes: Sequence[str], *args: Any, **kwargs: Any) -> Dict[str, Dict[str, Any]]:
        missing: List[str] = []
        for code in codes:
            key = str(code).upper()
            if key not in self._quote_cache and code not in missing:
                missing.append(code)
        if missing:
            fetched = self._base.fetch_batch(missing, *args, **kwargs) or {}
            for code in missing:
                key = str(code).upper()
                raw_item = fetched.get(code)
                if raw_item is None:
                    for fk, fv in fetched.items():
                        if str(fk).upper() == key:
                            raw_item = fv
                            break
                if raw_item is None:
                    self._quote_cache[key] = None
                else:
                    copied = copy.deepcopy(dict(raw_item))
                    self._quote_cache[key] = copied

        out: Dict[str, Dict[str, Any]] = {}
        for code in codes:
            cached = self._quote_cache.get(str(code).upper())
            if cached is not None:
                out[code] = copy.deepcopy(cached)
        return out

    def fetch(self, code: str, *args: Any, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.fetch_batch([code], *args, **kwargs).get(code)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


class _IsolatedParityFutuSyncService:
    """Deterministic storage-backed isolated Futu sync provider for L2 parity (never touches OpenD)."""

    def __init__(self, storage: Any) -> None:
        self._storage = storage

    def sync(
        self,
        *,
        account: str,
        dry_run: bool = True,
        confirm: bool = False,
        allow_empty_stock_snapshot: bool = False,
    ) -> Dict[str, Any]:
        holdings = self._storage.get_holdings(account=account, include_empty=True)
        futu_positions = sorted(
            [
                {
                    "asset_id": h.asset_id,
                    "asset_name": h.asset_name,
                    "asset_type": getattr(h.asset_type, "value", str(h.asset_type)),
                    "broker": h.broker,
                    "currency": h.currency,
                    "quantity": canonical_holding_number(Decimal(str(h.quantity))),
                }
                for h in holdings
                if holding_broker_scope(h.broker or "") == "futu"
            ],
            key=lambda item: (item["broker"], item["asset_id"]),
        )
        return {
            "success": True,
            "account": account,
            "broker": "富途",
            "dry_run": bool(dry_run),
            "confirm": bool(confirm),
            "source": "isolated-parity-futu-stub",
            "source_snapshot_id": "parity-snap-isolated",
            "sync_run_id": "parity-sync-isolated",
            "stages": {
                "preview" if dry_run else "apply": {
                    "to_create": 0,
                    "to_update": 0,
                    "to_delete": 0,
                    "unchanged": len(futu_positions),
                }
            },
            "positions": futu_positions,
        }


def _extract_nav_metrics_for_parity(item: Mapping[str, Any]) -> Dict[str, Any]:
    """Extract comparable calculated NAV fields + snapshot_plan_digest from a daily-job item."""
    nav_result = item.get("nav_result") if isinstance(item.get("nav_result"), Mapping) else {}
    nav_record = (
        item.get("nav_record")
        if isinstance(item.get("nav_record"), Mapping)
        else (nav_result.get("nav_record") if isinstance(nav_result.get("nav_record"), Mapping) else {})
    )
    snapshot = item.get("snapshot") if isinstance(item.get("snapshot"), Mapping) else {}
    snapshot_plan = (
        nav_result.get("snapshot_plan")
        if isinstance(nav_result.get("snapshot_plan"), Mapping)
        else (
            item.get("snapshot_plan")
            if isinstance(item.get("snapshot_plan"), Mapping)
            else {}
        )
    )
    details = (
        nav_record.get("details")
        if isinstance(nav_record.get("details"), Mapping)
        else (nav_result.get("details") if isinstance(nav_result.get("details"), Mapping) else {})
    )

    def _pick(field: str) -> Any:
        for src in (nav_record, nav_result, item):
            if field in src and src[field] is not None:
                return src[field]
        return None

    plan_digest = next((value for value in (
        nav_result.get("snapshot_plan_digest"),
        snapshot_plan.get("plan_digest"),
        details.get("snapshot_plan_digest"),
        snapshot.get("plan_digest"),
    ) if value is not None), None)

    metrics: Dict[str, Any] = {
        "account": item.get("account"),
        "status": item.get("status"),
        "success": item.get("success"),
        "date": item.get("date"),
        "snapshot_plan_digest": plan_digest if isinstance(plan_digest, str) and plan_digest.strip() else None,
    }
    for field in (
        "total_value",
        "nav",
        "shares",
        "share_change",
        "mtd_nav_change",
        "ytd_nav_change",
        "pnl",
        "mtd_pnl",
        "ytd_pnl",
    ):
        val = _pick(field)
        if val is not None:
            try:
                metrics[field] = canonical_decimal_text(val, field_name=field)
            except Exception:
                metrics[field] = None
        else:
            metrics[field] = None
    return metrics


def _validate_iso_date_arg(raw: Optional[str], *, label: str) -> str:
    if not isinstance(raw, str) or not ISO_DATE_RE.fullmatch(raw.strip()):
        raise MigrationError(
            f"{label} must be a valid YYYY-MM-DD date, got {raw!r}",
            code="MISSING_NAV_SCENARIO_DATES",
            details={"field": label, "value": raw},
        )
    text = raw.strip()
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise MigrationError(
            f"{label} is not a valid calendar date: {raw!r}",
            code="MISSING_NAV_SCENARIO_DATES",
            details={"field": label, "value": raw},
        ) from exc
    return text


def _extract_sanitized_nav_diagnostic(item):
    categories = {"option_market_session_not_closed", "option_calendar_unavailable", "option_fx_stale",
                  "option_close_unavailable", "missing_snapshot_price", "holdings_preflight_failed", "cash_flow_dataset_blocked", "unexpected_error"}
    stages = {"futu_sync", "holdings_preflight", "valuation_replay", "valuation_snapshot",
              "cash_flow_dataset", "snapshot_authority", "record_nav"}
    failure = item.get("failure") or {}
    diagnostic = {"account": item.get("account"),
                  "status": item.get("status") if item.get("status") in {"failed", "dry_run", "skipped_existing_nav", "holdings_preflight_failed", "recorded", "written", "partial", "holdings_confirmation_required", "holdings_evidence_unavailable", "nav_history_duplicate"} else "other",
                  "stage": item.get("stage") if item.get("stage") in stages else None}
    for key in ("first_error_category", "final_error_category"):
        diagnostic[key] = failure.get(key) if failure.get(key) in categories else None
        if diagnostic[key] is None and failure.get("code") in {"CASH_FLOW_DATASET_SCOPE_MISMATCH", "CASH_FLOW_DATASET_BLOCKED", "CASH_FLOW_EFFECT_GATE_INCOMPLETE"}:
            diagnostic[key] = "cash_flow_dataset_blocked"
    diagnostic["first_error_market"] = failure.get("first_error_market") if failure.get("first_error_market") in {"US", "HK"} else None
    count = failure.get("missing_price_count")
    diagnostic["missing_price_count"] = count if type(count) is int and count >= 0 else None
    exception = failure.get("exception_type")
    diagnostic["exception_type"] = exception if exception in {"ValueError", "RuntimeError", "TypeError", "KeyError", "TimeoutError", "PermissionError", "CashFlowDatasetRefusal", "HoldingsIntegrityError", "HoldingMutationProofError"} else None
    preflight = (item.get("holdings_preflight") or {}).get("status")
    diagnostic["preflight_status"] = preflight if preflight in {"valid", "valid_with_warnings", "holdings_confirmation_required", "holdings_preflight_failed", "holdings_evidence_unavailable", "passed", "failed", "ok", "blocked", "skipped"} else None
    return diagnostic


def _build_nav_parity_precheck(storage, accounts, existing_date, calculable_date, *, calendar, now_utc):
    from zoneinfo import ZoneInfo
    from src.app.nav_finality import evaluate_nav_finality
    from src.app.nav_valuation_evidence_service import evaluate_option_market_session

    def finalized(account, day):
        row = storage.get_nav_on_date(account, date.fromisoformat(day))
        return bool(row and evaluate_nav_finality(dict(row.details or {}), target_date=date.fromisoformat(day)).eligible)

    final_a = [a for a in accounts if finalized(a, existing_date)]
    final_b = [a for a in accounts if finalized(a, calculable_date)]
    context = {}
    markets = set()
    for account in accounts:
        options = [h for h in storage.get_holdings(account)
                   if h.quantity != 0 and getattr(h.asset_type, "value", h.asset_type) == "option"]
        option_markets = set()
        for holding in options:
            market, separator, contract = str(holding.asset_id or "").partition(".")
            option_markets.add(market if separator == "." and contract.strip() and market in {"US", "HK"} else "INVALID")
        option_markets = sorted(option_markets)
        markets.update(option_markets)
        try:
            config.get_futu_profile(account)
            has_profile = True
        except (ValueError, TypeError):
            has_profile = False
        context[account] = {"has_futu_profile": has_profile, "has_nonzero_options": bool(options), "option_markets": option_markets}
    sessions = [evaluate_option_market_session(m, date.fromisoformat(calculable_date), calendar=calendar, now_utc=now_utc) for m in sorted(markets - {"INVALID"})]
    issues = [{"code": x["reason"], "market": x["market"], "session_date": x["session_date"]} for x in sessions if not x["eligible"]]
    if "INVALID" in markets:
        issues.append({"code": "invalid_option_market", "market": "INVALID", "session_date": None})
    calendar_b = calendar.explain(calculable_date)
    return {"checked_at_utc": now_utc.isoformat(), "beijing_date": now_utc.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat(), "timezone": "Asia/Shanghai",
            "scenario_a": {"date": existing_date, "calendar": calendar.explain(existing_date), "finalized_accounts": final_a, "non_finalized_accounts": [a for a in accounts if a not in final_a], "all_finalized": len(final_a) == len(accounts)},
            "scenario_b": {"date": calculable_date, "calendar": calendar_b, "already_finalized_accounts": final_b, "unfinalized_accounts": [a for a in accounts if a not in final_b], "none_finalized": not final_b, "account_context": context, "option_market_sessions": sessions, "window_ready": calendar_b.get("business_day") is True and not final_b and not issues, "window_issues": issues}}


def verify_l2_parity(
    *,
    feishu_storage: Any,
    sqlite_path: Path | str,
    accounts: Sequence[str],
    as_of_month: str,
    price_fetcher: Any = None,
    now_utc: Optional[datetime] = None,
    holdings_preflight_factory: Optional[Callable[[Any], Any]] = None,
    option_close_fetcher: Optional[Callable[..., Any]] = None,
    calendar: Optional[BusinessCalendarService] = None,
    data_dir: Optional[Path | str] = None,
    effects_db_path: Optional[Path | str] = None,
    operation_db_path: Optional[Path | str] = None,
    existing_nav_date: Optional[str] = None,
    calculable_nav_date: Optional[str] = None,
    futu_sync_service_factory: Optional[Callable[[Any, str], Any]] = None,
) -> Dict[str, Any]:
    """Phase 2 L2: Isolated 13-route OM V1 HTTP parity + dual-scenario daily-job dry-run parity."""
    from src.maintenance.parity_nav_nulls import ParityNavTrial, assess_nav_nulls

    target_accounts = resolve_nav_accounts(accounts)
    from fastapi.testclient import TestClient
    from src.app.daily_nav_job_service import DailyNavJobService
    from src.portfolio import PortfolioManager
    import src.price_fetcher as _pf_mod
    from src.service.application import PortfolioService
    from src.service.http import PM_API_VERSION, create_app

    if feishu_storage is None:
        raise MigrationError(
            "verify_l2_parity requires an explicit feishu_storage instance",
            code="FEISHU_STORAGE_REQUIRED",
        )
    resolved_sqlite = Path(sqlite_path).expanduser().resolve()
    if not resolved_sqlite.is_file():
        raise MigrationError(
            f"staged portfolio.sqlite3 not found for L2 parity: {resolved_sqlite}",
            code="MISSING_SQLITE_DB",
        )
    resolved_data, resolved_effects, resolved_op = _resolve_local_workflow_paths(
        data_dir=data_dir,
        effects_db_path=effects_db_path,
        operation_db_path=operation_db_path,
    )
    if resolved_effects is None or not resolved_effects.is_file():
        raise MigrationError(
            f"cash_flow_effects.sqlite3 is required for L2 parity: {resolved_effects}",
            code="MISSING_EFFECTS_DB",
        )
    if resolved_op is None or not resolved_op.is_file():
        raise MigrationError(
            f"pm_operation_state.sqlite3 is required for L2 parity: {resolved_op}",
            code="MISSING_OPERATION_DB",
        )

    validated_existing_nav_date = _validate_iso_date_arg(existing_nav_date, label="existing_nav_date")
    validated_calculable_nav_date = _validate_iso_date_arg(calculable_nav_date, label="calculable_nav_date")
    if validated_existing_nav_date == validated_calculable_nav_date:
        raise MigrationError(
            f"existing_nav_date and calculable_nav_date must be distinct dates, got {validated_existing_nav_date!r}",
            code="MISSING_NAV_SCENARIO_DATES",
        )

    if not target_accounts:
        raise ValueError("verify_l2_parity requires at least one account")
    primary_account = target_accounts[0]
    accounts_csv = ",".join(target_accounts)
    frozen_calendar = _freeze_parity_calendar(calendar)
    frozen_option_close_fetcher = _FrozenParityOptionCloseFetcher(option_close_fetcher)

    # Freeze and validate both Scenario A and Scenario B dates BEFORE executing either backend (R05).
    try:
        frozen_calendar.explain(validated_existing_nav_date)
    except Exception as exc:
        raise MigrationError(
            f"trading calendar unavailable for existing_nav_date {validated_existing_nav_date}: {exc}",
            code="CALENDAR_UNAVAILABLE",
            details={"existing_nav_date": validated_existing_nav_date, "error": str(exc)},
        ) from exc

    try:
        calc_calendar_info = frozen_calendar.explain(validated_calculable_nav_date)
    except Exception as exc:
        raise MigrationError(
            f"trading calendar unavailable for calculable_nav_date {validated_calculable_nav_date}: {exc}",
            code="NON_BUSINESS_CALCULABLE_NAV_DATE",
            details={"calculable_nav_date": validated_calculable_nav_date, "error": str(exc)},
        ) from exc
    if calc_calendar_info.get("business_day") is not True:
        raise MigrationError(
            f"calculable_nav_date {validated_calculable_nav_date} is not an open business day "
            f"(reason={calc_calendar_info.get('reason')!r}); Scenario B requires a real trading day",
            code="NON_BUSINESS_CALCULABLE_NAV_DATE",
            details={
                "calculable_nav_date": validated_calculable_nav_date,
                "calendar": calc_calendar_info,
            },
        )

    # Pick the first configured Futu account for Futu-specific routes (fall back to primary_account).
    futu_account = primary_account
    for candidate_acc in target_accounts:
        try:
            config.get_futu_profile(candidate_acc)
        except (ValueError, TypeError):
            continue
        else:
            futu_account = candidate_acc
            break

    # Pick an account slug guaranteed NOT configured in futu.profiles for 400 negative test.
    configured_profiles = config.get("futu.profiles", {})
    configured_profile_keys = set(configured_profiles.keys()) if isinstance(configured_profiles, Mapping) else set()
    unconfigured_account = "unconfigured_parity_acct"
    while unconfigured_account in configured_profile_keys:
        unconfigured_account = f"{unconfigured_account}_x"

    # Freeze ONE shared price & FX snapshot across both Feishu and SQLite runs (v7 §6.4).
    base_price_fetcher = (
        price_fetcher
        if price_fetcher is not None
        else _pf_mod.PriceFetcher(cache_writes=False)
    )
    frozen_price_fetcher = _FrozenParityPriceFetcher(base_price_fetcher)
    frozen_price_fetcher.fetch_exchange_rates_with_evidence()
    prefetch_storage = SqliteStorage(db_path=resolved_sqlite, data_dir=resolved_data)
    all_codes: set[str] = set()
    name_map: Dict[str, str] = {}
    asset_type_map: Dict[str, Any] = {}
    for account in target_accounts:
        for holding in prefetch_storage.get_holdings(account):
            if holding.quantity == 0 or getattr(holding.asset_type, "value", holding.asset_type) == "option":
                continue
            all_codes.add(holding.asset_id)
            for key in (holding.asset_id, holding.asset_id.upper()):
                name_map[key] = holding.asset_name
                asset_type_map[key] = holding.asset_type
    if all_codes:
        frozen_price_fetcher.fetch_batch(sorted(all_codes), name_map=name_map, asset_type_map=asset_type_map)


    resolved_now_utc = now_utc or datetime.now(UTC)
    nav_precheck = _build_nav_parity_precheck(prefetch_storage, target_accounts, validated_existing_nav_date,
                                            validated_calculable_nav_date, calendar=frozen_calendar, now_utc=resolved_now_utc)
    nav_diagnostics: Dict[str, Any] = {}

    # Build the 13 OM V1 HTTP test cases with explicit expected status, V1 header & semantic checks (v7 §5.1).
    http_cases: List[Dict[str, Any]] = [
        {
            "id": "01a_accounts_with_default",
            "method": "GET",
            "url": "/api/v1/accounts?include_default=true",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "01b_accounts_no_default",
            "method": "GET",
            "url": "/api/v1/accounts?include_default=false",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "02_accounts_overview",
            "method": "GET",
            "url": f"/api/v1/accounts/overview?accounts={accounts_csv}",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "03a_holdings_all",
            "method": "GET",
            "url": f"/api/v1/holdings?account={primary_account}&include_cash=true&include_price=true",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "03b_holdings_grouped",
            "method": "GET",
            "url": f"/api/v1/holdings?account={primary_account}&include_cash=false&group_by_market=true&include_price=true",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "04_cash",
            "method": "GET",
            "url": f"/api/v1/cash?account={primary_account}",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "05_cash_flows",
            "method": "GET",
            "url": f"/api/v1/cash-flows?account={primary_account}",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "06_nav",
            "method": "GET",
            "url": f"/api/v1/nav?account={primary_account}&days=365",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "07a_distribution_type",
            "method": "GET",
            "url": f"/api/v1/distribution?accounts={accounts_csv}&group_cash=true",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "07b_distribution_asset_noval",
            "method": "GET",
            "url": f"/api/v1/distribution?account={primary_account}&by_asset=true&include_value=false",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "08a_report_full_v1",
            "method": "GET",
            "url": f"/api/v1/report/full?account={primary_account}",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "08b_report_full_payload",
            "method": "GET",
            "url": f"/report/full?account={primary_account}",
            "expected_status": 200,
            "expect_v1_header": False,
            "expect_success": True,
        },
        {
            "id": "09a_capital_facts_mtd",
            "method": "GET",
            "url": f"/api/v1/analysis/capital-facts?account={primary_account}&period=mtd&as_of_month={as_of_month}",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "09b_capital_facts_ytd",
            "method": "GET",
            "url": f"/api/v1/analysis/capital-facts?account={primary_account}&period=ytd&as_of_month={as_of_month}",
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "10a_valuation_evidence_all",
            "method": "POST",
            "url": "/api/v1/analysis/valuation-evidence",
            "json": {"accounts": target_accounts, "holdings_scope": "all"},
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "10b_valuation_evidence_non_futu",
            "method": "POST",
            "url": "/api/v1/analysis/valuation-evidence",
            "json": {"accounts": target_accounts, "holdings_scope": "non_futu"},
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
        },
        {
            "id": "11a_futu_holdings_sync_dry_run",
            "method": "POST",
            "url": "/api/v1/futu/holdings/sync",
            "json": {"account": futu_account, "dry_run": True, "confirm": False},
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
            "expected_dry_run": True,
        },
        {
            "id": "11b_futu_holdings_sync_confirm_isolated",
            "method": "POST",
            "url": "/api/v1/futu/holdings/sync",
            "json": {"account": futu_account, "dry_run": False, "confirm": True},
            "expected_status": 200,
            "expect_v1_header": True,
            "expect_success": True,
            "expected_dry_run": False,
        },
        {
            "id": "12a_futu_durable_refresh_req",
            "method": "POST",
            "url": "/api/v1/futu/holdings/durable-refresh-requests",
            "json": {"account": futu_account, "request_id": "parity-durable-001"},
            "preserve_request_id": True,
            "expected_status": 202,
            "expect_v1_header": True,
            "expect_success": True,
            "expected_status_field": "accepted",
        },
        {
            "id": "12b_futu_durable_refresh_dup",
            "method": "POST",
            "url": "/api/v1/futu/holdings/durable-refresh-requests",
            "json": {"account": futu_account, "request_id": "parity-durable-001"},
            "preserve_request_id": True,
            "expected_status": 202,
            "expect_v1_header": True,
            "expect_success": True,
            "expected_status_field": "accepted",
        },
        {
            "id": "12c_futu_durable_refresh_invalid_422",
            "method": "POST",
            "url": "/api/v1/futu/holdings/durable-refresh-requests",
            "json": {"account": "BAD ACCOUNT!", "request_id": "parity-bad-001"},
            "expected_status": 422,
            "expect_v1_header": True,
        },
        {
            "id": "12d_futu_durable_refresh_unconfigured_400",
            "method": "POST",
            "url": "/api/v1/futu/holdings/durable-refresh-requests",
            "json": {"account": unconfigured_account, "request_id": "parity-unconfigured-001"},
            "expected_status": 400,
            "expect_v1_header": True,
            "expect_success": False,
            "expected_error_code": "INPUT_ERROR",
        },
        {
            "id": "12e_futu_durable_refresh_unavailable_503",
            "method": "POST",
            "url": "/api/v1/futu/holdings/durable-refresh-requests",
            "json": {"account": futu_account, "request_id": "parity-503-001"},
            "expected_status": 503,
            "expect_v1_header": True,
            "expect_success": False,
            "expected_error_code": "PM_SERVICE_UNAVAILABLE",
            "inject_op_store_error": True,
        },
        {
            "id": "13a_futu_legacy_refresh_req",
            "method": "POST",
            "url": "/api/v1/futu/holdings/refresh-requests",
            "json": {"account": futu_account, "request_id": "parity-legacy-001"},
            "preserve_request_id": True,
            "expected_status": 202,
            "expect_v1_header": True,
            "expect_success": True,
            "expected_status_field": "accepted",
        },
        {
            "id": "13b_futu_legacy_refresh_invalid_422",
            "method": "POST",
            "url": "/api/v1/futu/holdings/refresh-requests",
            "json": {"account": "BAD!", "request_id": "parity-legacy-bad"},
            "expected_status": 422,
            "expect_v1_header": True,
        },
    ]

    with tempfile.TemporaryDirectory(prefix="pm_l2_parity_") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        # Capture ONE consistent seed snapshot BEFORE running either backend (v7 §6.4).
        seed_dir = tmp_root / "seed"
        seed_eff, seed_op = _copy_workflow_state_to_isolated_dir(
            seed_dir,
            effects_db_path=resolved_effects,
            operation_db_path=resolved_op,
            data_dir=resolved_data,
        )
        assert seed_eff is not None and seed_op is not None
        _sqlite_backup_file(resolved_sqlite, seed_dir / "portfolio.sqlite3")

        cutover_val: Optional[str] = None
        c_ro = _open_readonly(seed_eff)
        try:
            row = c_ro.execute(
                "SELECT value FROM effect_meta WHERE key = 'cutover_date'"
            ).fetchone()
            if row:
                cutover_val = str(row["value"])
        finally:
            c_ro.close()

        # Pre-clone identical starting copies for BOTH backends before executing either one.
        backend_iso_dirs: Dict[str, tuple[Path, Path, Path]] = {}
        for backend_name in ("feishu", "sqlite"):
            iso_dir = tmp_root / f"{backend_name}_iso"
            iso_eff, iso_op = _clone_isolated_seed_dir(seed_dir, iso_dir)
            assert iso_eff is not None and iso_op is not None
            backend_iso_dirs[backend_name] = (iso_dir, iso_eff, iso_op)

        backend_outputs: Dict[str, Dict[str, Any]] = {}
        for backend_name in ("feishu", "sqlite"):
            iso_dir, iso_eff, iso_op = backend_iso_dirs[backend_name]
            iso_sqlite = iso_dir / "portfolio.sqlite3"

            with _isolated_data_dir_env(
                iso_dir,
                sqlite_path=iso_sqlite,
                effects_db_path=iso_eff,
                cutover_date=cutover_val,
                storage_backend=backend_name,
            ):
                if backend_name == "sqlite":
                    storage = SqliteStorage(db_path=iso_sqlite, data_dir=iso_dir)
                else:
                    storage = feishu_storage
                storage = _ScopedParityStorage(storage, target_accounts)
                op_store = OperationStateStore(iso_op, data_dir=iso_dir)
                portfolio = PortfolioManager(
                    storage, price_fetcher=frozen_price_fetcher,
                    option_calendar=frozen_calendar, option_close_now_utc=resolved_now_utc,
                    option_close_fetcher=frozen_option_close_fetcher,
                )
                service = PortfolioService(
                    storage=storage,
                    portfolio=portfolio,
                    price_fetcher=frozen_price_fetcher,
                    operation_state_store=op_store,
                    default_account=primary_account,
                )

                # ALWAYS enforce an isolated Futu sync provider — never fall through to real OpenD!
                def _isolated_sync(
                    *,
                    account=None,
                    dry_run=True,
                    confirm=False,
                    allow_empty_stock_snapshot=False,
                    _storage=storage,
                ):
                    resolved_acc = account or primary_account
                    sync_svc = (
                        futu_sync_service_factory(_storage, resolved_acc)
                        if futu_sync_service_factory is not None
                        else None
                    )
                    if sync_svc is None:
                        sync_svc = _IsolatedParityFutuSyncService(_storage)
                    return sync_svc.sync(
                        account=resolved_acc,
                        dry_run=dry_run,
                        confirm=confirm,
                        allow_empty_stock_snapshot=allow_empty_stock_snapshot,
                    )

                service.sync_futu_holdings = _isolated_sync  # type: ignore[method-assign]

                # Prevent legacy background refresh-requests from touching real OpenD.
                service.refresh_futu_holdings = lambda *, account, request_id: {  # type: ignore[method-assign]
                    "success": True,
                    "account": account,
                    "request_id": request_id,
                    "stubbed": True,
                }

                app = create_app(service=service)
                client = TestClient(app, client=("127.0.0.1", 50000), raise_server_exceptions=False)

                orig_pf_cls = _pf_mod.PriceFetcher
                _pf_mod.PriceFetcher = lambda *_a, **_kw: frozen_price_fetcher  # type: ignore[misc,assignment]
                try:
                    route_results: Dict[str, Dict[str, Any]] = {}
                    for case in http_cases:
                        orig_accept = None
                        if case.get("inject_op_store_error"):
                            orig_accept = op_store.accept_futu_refresh

                            def _fail_accept(*_a: Any, **_kw: Any) -> Any:
                                raise RuntimeError("injected operation_state unavailable for 503 parity")

                            op_store.accept_futu_refresh = _fail_accept  # type: ignore[method-assign]
                        try:
                            if case["method"] == "GET":
                                resp = client.get(case["url"])
                            else:
                                resp = client.post(case["url"], json=case.get("json") or {})
                        finally:
                            if orig_accept is not None:
                                op_store.accept_futu_refresh = orig_accept  # type: ignore[method-assign]

                        clock_issues: List[str] = []
                        try:
                            body = resp.json()
                        except ValueError:
                            body = {"_non_json_body": resp.text}
                        preserve_req_id = bool(
                            case.get("preserve_request_id", False)
                            and isinstance(body, dict)
                            and body.get("success") is True
                        )
                        normalized_body = _validate_and_normalize_http_payload(
                            body,
                            backend_name=backend_name,
                            preserve_request_id=preserve_req_id,
                            clock_issues=clock_issues,
                        )
                        route_results[case["id"]] = {
                            "status_code": resp.status_code,
                            "api_version": resp.headers.get("X-PM-API-Version"),
                            "body": normalized_body,
                            "clock_issues": clock_issues,
                        }
                finally:
                    _pf_mod.PriceFetcher = orig_pf_cls

                # Dual-scenario daily-job --dry-run (both Scenario A and Scenario B mandatory)
                nav_scenarios: Dict[str, Any] = {}
                job = DailyNavJobService(
                    storage=storage,
                    portfolio=portfolio,
                    default_account=primary_account,
                    calendar=frozen_calendar,
                    option_close_now_utc=resolved_now_utc,
                    option_close_fetcher=frozen_option_close_fetcher,
                    holdings_preflight=holdings_preflight_factory(storage) if holdings_preflight_factory else None,
                    valuation_evidence_store=NavValuationEvidenceStore(
                        root=iso_dir / "nav_valuation_evidence"
                    ),
                )
                res_a = job.run(
                    accounts=target_accounts,
                    nav_date=validated_existing_nav_date,
                    dry_run=True,
                    confirm=False,
                    force_non_business_day=True,
                )
                nav_scenarios["scenario_a_existing_final"] = {
                    "success": res_a.get("success"),
                    "status": res_a.get("status"),
                    "calendar": res_a.get("calendar"),
                    "summary": res_a.get("summary"),
                    "items": [
                        _extract_nav_metrics_for_parity(item)
                        for item in (res_a.get("items") or [])
                    ],
                }

                # Scenario B MUST run as a genuine open business day without forcing non-business days (R05).
                with ParityNavTrial(portfolio) as trial:
                    res_b = job.run(
                        accounts=target_accounts,
                        nav_date=validated_calculable_nav_date,
                        dry_run=True,
                        confirm=False,
                        force_non_business_day=False,
                    )
                nav_scenarios["scenario_b_calculable_day"] = {
                    "success": res_b.get("success"),
                    "status": res_b.get("status"),
                    "calendar": res_b.get("calendar"),
                    "summary": res_b.get("summary"),
                    "items": [
                        _extract_nav_metrics_for_parity(item)
                        for item in (res_b.get("items") or [])
                    ],
                }

                nav_diagnostics[backend_name] = {
                    "scenario_a": [_extract_sanitized_nav_diagnostic(item) for item in res_a.get("items", [])],
                    "scenario_b": [_extract_sanitized_nav_diagnostic(item) for item in res_b.get("items", [])],
                }
                backend_outputs[backend_name] = {
                    "raw_b": res_b,
                    "trial": trial,
                    "routes": route_results,
                    "nav_scenarios": nav_scenarios,
                }

    null_permissions, null_exceptions, null_refusals = assess_nav_nulls(
        backend_outputs, target_accounts, validated_calculable_nav_date, frozen_calendar,
    )

    # Diff all 13 HTTP routes with strict expected status, header & semantic assertions (v7 §5.1).
    route_diffs: List[Dict[str, Any]] = []
    route_summary: Dict[str, Dict[str, Any]] = {}
    baseline_blockers: List[Dict[str, Any]] = []
    verified_case_ids: List[str] = []
    failed_case_ids: List[str] = []

    for case in http_cases:
        cid = case["id"]
        f_res = backend_outputs["feishu"]["routes"][cid]
        s_res = backend_outputs["sqlite"]["routes"][cid]
        expected_status = int(case["expected_status"])
        expect_v1_header = bool(case.get("expect_v1_header", True))
        issues: List[str] = []

        if f_res["status_code"] != expected_status:
            issues.append(
                f"feishu status_code {f_res['status_code']} != expected {expected_status}"
            )
        if s_res["status_code"] != expected_status:
            issues.append(
                f"sqlite status_code {s_res['status_code']} != expected {expected_status}"
            )
        if f_res["status_code"] != s_res["status_code"]:
            issues.append(
                f"status_code mismatch: feishu={f_res['status_code']}, sqlite={s_res['status_code']}"
            )
        if expected_status < 500 and (f_res["status_code"] >= 500 or s_res["status_code"] >= 500):
            issues.append(
                f"unexpected 5xx response (feishu={f_res['status_code']}, sqlite={s_res['status_code']})"
            )
        if expect_v1_header:
            if f_res["api_version"] != PM_API_VERSION or s_res["api_version"] != PM_API_VERSION:
                issues.append(
                    f"X-PM-API-Version mismatch: feishu={f_res['api_version']!r}, sqlite={s_res['api_version']!r}"
                )

        for label, res_obj in (("feishu", f_res), ("sqlite", s_res)):
            body = res_obj["body"]
            if "expect_success" in case:
                if not isinstance(body, dict) or body.get("success") is not case["expect_success"]:
                    issues.append(
                        f"{label} body.success expected {case['expect_success']!r}, "
                        f"got {body.get('success') if isinstance(body, dict) else type(body).__name__!r}"
                    )
            if "expected_error_code" in case:
                if not isinstance(body, dict) or body.get("error_code") != case["expected_error_code"]:
                    issues.append(
                        f"{label} body.error_code expected {case['expected_error_code']!r}, "
                        f"got {body.get('error_code') if isinstance(body, dict) else None!r}"
                    )
            if "expected_status_field" in case:
                if not isinstance(body, dict) or body.get("status") != case["expected_status_field"]:
                    issues.append(
                        f"{label} body.status expected {case['expected_status_field']!r}, "
                        f"got {body.get('status') if isinstance(body, dict) else None!r}"
                    )
            if "expected_dry_run" in case:
                if not isinstance(body, dict) or body.get("dry_run") is not case["expected_dry_run"]:
                    issues.append(
                        f"{label} body.dry_run expected {case['expected_dry_run']!r}, "
                        f"got {body.get('dry_run') if isinstance(body, dict) else None!r}"
                    )

        if f_res["clock_issues"] or s_res["clock_issues"]:
            issues.append(
                f"clock/id validation issues: feishu={f_res['clock_issues']}, sqlite={s_res['clock_issues']}"
            )
        if _canonical_json(f_res["body"]) != _canonical_json(s_res["body"]):
            issues.append("response body mismatch")

        passed = len(issues) == 0
        route_summary[cid] = {
            "url": case["url"],
            "expected_status": expected_status,
            "feishu_status": f_res["status_code"],
            "sqlite_status": s_res["status_code"],
            "feishu_api_version": f_res["api_version"],
            "sqlite_api_version": s_res["api_version"],
            "passed": passed,
            "issues": issues,
        }
        if passed:
            verified_case_ids.append(cid)
        else:
            failed_case_ids.append(cid)
            diff_entry: Dict[str, Any] = {
                "case_id": cid,
                "url": case["url"],
                "expected_status": expected_status,
                "issues": issues,
                "feishu": f_res,
                "sqlite": s_res,
            }
            if (
                case.get("known_baseline_contract_note")
                and f_res["status_code"] == 500
                and s_res["status_code"] == 500
            ):
                diff_entry["baseline_contract_blocker"] = case["known_baseline_contract_note"]
                baseline_blockers.append({
                    "case_id": cid,
                    "url": case["url"],
                    "feishu_status": f_res["status_code"],
                    "sqlite_status": s_res["status_code"],
                    "note": case["known_baseline_contract_note"],
                })
            route_diffs.append(diff_entry)

    # Diff dual-scenario daily-job results (both Scenario A and Scenario B strictly required)
    nav_diffs: List[Dict[str, Any]] = []
    f_nav = backend_outputs["feishu"]["nav_scenarios"]
    s_nav = backend_outputs["sqlite"]["nav_scenarios"]
    expected_account_set = set(target_accounts)
    for refusal in null_refusals:
        nav_diffs.append({"scenario": "scenario_b_calculable_day", **refusal})

    fa = f_nav.get("scenario_a_existing_final")
    sa = s_nav.get("scenario_a_existing_final")
    if _canonical_json(fa) != _canonical_json(sa):
        nav_diffs.append({"scenario": "scenario_a_existing_final", "feishu": fa, "sqlite": sa})
    for label, sc in (("feishu", fa), ("sqlite", sa)):
        items = (sc or {}).get("items", [])
        actual_accounts = {str(item.get("account") or "") for item in items}
        if len(items) != len(target_accounts) or actual_accounts != expected_account_set:
            nav_diffs.append({
                "scenario": "scenario_a_existing_final",
                "backend": label,
                "reason": f"expected accounts {sorted(expected_account_set)}, got {sorted(actual_accounts)}",
            })
        for item in items:
            if item.get("status") != "skipped_existing_nav":
                nav_diffs.append({
                    "scenario": "scenario_a_existing_final",
                    "backend": label,
                    "reason": "expected skipped_existing_nav",
                    "item": item,
                })

    fb = f_nav.get("scenario_b_calculable_day")
    sb = s_nav.get("scenario_b_calculable_day")
    if _canonical_json(fb) != _canonical_json(sb):
        nav_diffs.append({"scenario": "scenario_b_calculable_day", "feishu": fb, "sqlite": sb})
    for label, sc in (("feishu", fb), ("sqlite", sb)):
        sc_calendar = (sc or {}).get("calendar")
        if not isinstance(sc_calendar, Mapping) or sc_calendar.get("business_day") is not True:
            nav_diffs.append({
                "scenario": "scenario_b_calculable_day",
                "backend": label,
                "reason": "calculable_nav_date calendar did not resolve to an open business day",
                "calendar": sc_calendar,
            })
        if (sc or {}).get("status") == "skipped_non_business_day":
            nav_diffs.append({
                "scenario": "scenario_b_calculable_day",
                "backend": label,
                "reason": "scenario_b_calculable_day was skipped as non-business day",
                "calendar": sc_calendar,
            })
        items = (sc or {}).get("items", [])
        actual_accounts = {str(item.get("account") or "") for item in items}
        if len(items) != len(target_accounts) or actual_accounts != expected_account_set:
            nav_diffs.append({
                "scenario": "scenario_b_calculable_day",
                "backend": label,
                "reason": f"expected accounts {sorted(expected_account_set)}, got {sorted(actual_accounts)}",
            })
        for item in items:
            if item.get("success") is not True or item.get("status") != "dry_run" or item.get("date") != validated_calculable_nav_date:
                nav_diffs.append({
                    "scenario": "scenario_b_calculable_day",
                    "backend": label,
                    "reason": "account did not calculate non-skipped NAV successfully",
                    "item": item,
                })
            elif any(item.get(m) is None and m not in null_permissions.get(item.get("account"), set()) for m in ("total_value", "nav", "shares", "share_change", "mtd_nav_change", "ytd_nav_change", "pnl", "mtd_pnl", "ytd_pnl", "snapshot_plan_digest")):
                nav_diffs.append({
                    "scenario": "scenario_b_calculable_day",
                    "backend": label,
                    "reason": "calculated NAV item missing required metrics or snapshot_plan_digest",
                    "item": item,
                })

    ok = len(route_diffs) == 0 and len(nav_diffs) == 0
    return {
        "success": ok,
        "ok": ok,
        "accounts": target_accounts,
        "configured_accounts": nav_accounts(),
        "complete_business_scope": set(target_accounts) == set(nav_accounts()),
        "as_of_month": as_of_month,
        "existing_nav_date": validated_existing_nav_date,
        "calculable_nav_date": validated_calculable_nav_date,
        "route_case_count": len(http_cases),
        "verified_case_count": len(verified_case_ids),
        "verified_case_ids": verified_case_ids,
        "failed_case_ids": failed_case_ids,
        "route_diff_count": len(route_diffs),
        "route_diffs": route_diffs,
        "route_summary": route_summary,
        "baseline_blockers": baseline_blockers,
        "nav_diff_count": len(nav_diffs),
        "nav_diffs": nav_diffs,
        "nav_precheck": nav_precheck,
        "nav_null_exceptions": null_exceptions,
        "nav_null_refusals": null_refusals,
        "nav_diagnostics": nav_diagnostics,
        "nav_scenarios": {
            "feishu": f_nav,
            "sqlite": s_nav,
        },
    }


def _bind_combined_shadow_result(path: Path, *, eligible: bool, null_exceptions: list) -> None:
    conn = sqlite3.connect(path)
    try:
        with conn:
            meta = dict(conn.execute("SELECT key,value FROM effect_meta"))
            raw = meta["shadow_binding_json"]
            if hashlib.sha256(raw.encode()).hexdigest() != meta["shadow_binding_sha256"]:
                raise MigrationError("shadow binding changed before L2 completion", code="STALE_SHADOW_EFFECTS_DB")
            binding = json.loads(raw)
            binding.update(complete_account_scope=eligible, l2_verification_pending=False,
                           nav_null_exceptions=null_exceptions)
            serialized = _canonical_json(binding)
            conn.executemany("UPDATE effect_meta SET value=? WHERE key=?", [
                (serialized, "shadow_binding_json"),
                (hashlib.sha256(serialized.encode()).hexdigest(), "shadow_binding_sha256"),
            ])
    finally:
        conn.close()


def run_parity_check(
    *,
    sqlite_path: Path | str,
    feishu_storage: Any = None,
    from_export_dir: Optional[Path | str] = None,
    accounts: Optional[Sequence[str]] = None,
    as_of_month: Optional[str] = None,
    price_fetcher: Any = None,
    now_utc: Optional[datetime] = None,
    holdings_preflight_factory: Optional[Callable[[Any], Any]] = None,
    option_close_fetcher: Optional[Callable[..., Any]] = None,
    calendar: Optional[BusinessCalendarService] = None,
    data_dir: Optional[Path | str] = None,
    effects_db_path: Optional[Path | str] = None,
    operation_db_path: Optional[Path | str] = None,
    existing_nav_date: Optional[str] = None,
    calculable_nav_date: Optional[str] = None,
    include_l2: bool = True,
    include_shadow: bool = True,
    futu_sync_service_factory: Optional[Callable[[Any, str], Any]] = None,
    out_sqlite_shadow_effects_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Combined Phase 2 parity check (L1 + Phase 1 shadow scan + L2 13-route OM HTTP)."""
    business_requested = from_export_dir is None and (include_shadow or include_l2)
    resolved_accounts = resolve_nav_accounts(accounts) if business_requested else []
    if feishu_storage is not None and from_export_dir is not None:
        raise ValueError("specify either feishu_storage or from_export_dir, not both")

    # Resolve live FeishuStorage ONCE and share across L1, shadow, and L2.
    resolved_feishu_storage = feishu_storage
    if from_export_dir is None and resolved_feishu_storage is None:
        from src.feishu_storage import FeishuStorage

        resolved_feishu_storage = FeishuStorage()

    l1 = verify_l1_data_parity(
        sqlite_path=sqlite_path,
        feishu_storage=resolved_feishu_storage,
        from_export_dir=from_export_dir,
    )
    result: Dict[str, Any] = {
        "l1": l1,
        "shadow": None,
        "l2": None,
    }

    if from_export_dir is not None:
        mode = "l1_static_export_only"
        include_l2 = False
        include_shadow = False
    elif include_shadow and include_l2:
        mode = "full_parity"
    else:
        mode = "partial_diagnostic"

    resolved_data, resolved_effects, resolved_op = _resolve_local_workflow_paths(
        data_dir=data_dir,
        effects_db_path=effects_db_path,
        operation_db_path=operation_db_path,
    )
    shared_calendar = _freeze_parity_calendar(calendar)

    if include_shadow:
        result["shadow"] = run_shadow_workflow_parity(
            feishu_storage=resolved_feishu_storage,
            sqlite_path=sqlite_path,
            effects_db_path=resolved_effects,
            operation_db_path=resolved_op,
            data_dir=resolved_data,
            calendar=shared_calendar,
            accounts=resolved_accounts,
            _l2_pending=include_l2,
            out_sqlite_shadow_effects_path=out_sqlite_shadow_effects_path,
        )

    if include_l2:
        resolved_month = as_of_month or bj_today().strftime("%Y-%m")
        result["l2"] = verify_l2_parity(
            feishu_storage=resolved_feishu_storage,
            sqlite_path=sqlite_path,
            accounts=resolved_accounts,
            as_of_month=resolved_month,
            price_fetcher=price_fetcher,
            now_utc=now_utc,
            holdings_preflight_factory=holdings_preflight_factory,
            option_close_fetcher=option_close_fetcher,
            calendar=shared_calendar,
            data_dir=resolved_data,
            effects_db_path=resolved_effects,
            operation_db_path=resolved_op,
            existing_nav_date=existing_nav_date,
            calculable_nav_date=calculable_nav_date,
            futu_sync_service_factory=futu_sync_service_factory,
        )

    all_ok = bool(l1["ok"])
    if include_shadow:
        all_ok = all_ok and (result["shadow"] is not None and bool(result["shadow"]["ok"]))
    if include_l2:
        all_ok = all_ok and (result["l2"] is not None and bool(result["l2"]["ok"]))

    null_exceptions = (result.get("l2") or {}).get("nav_null_exceptions", [])
    null_refusals = (result.get("l2") or {}).get("nav_null_refusals", [])
    business_complete = business_requested and set(resolved_accounts) == set(nav_accounts())
    full_storage_scope = set(resolved_accounts) == set(_sqlite_account_ids(Path(sqlite_path)))
    if mode == "full_parity":
        mode = ("full_parity" if full_storage_scope else "business_parity") if business_complete else "partial_diagnostic"
    if (null_exceptions or null_refusals) and mode == "full_parity":
        mode = "business_parity"
    if include_l2 and result.get("shadow") and result["shadow"].get("shadow_effects_path"):
        _bind_combined_shadow_result(
            Path(result["shadow"]["shadow_effects_path"]),
            eligible=bool(all_ok and full_storage_scope and business_complete and not null_exceptions),
            null_exceptions=null_exceptions,
        )
    result["accounts"] = resolved_accounts
    result["mode"] = mode
    result["coverage"] = {
        "foreign_fx_coverage_status": ((result["shadow"] or {}).get("fx_confirmation_coverage") or {}).get("status", "shadow_not_run"),
        "foreign_fx_covered": bool(((result["shadow"] or {}).get("fx_confirmation_coverage") or {}).get("covered", False)),
        "l1": True,
        "business_accounts": resolved_accounts,
        "complete_business_parity": bool(business_complete and include_shadow and include_l2),
        "shadow": result["shadow"] is not None,
        "l2": result["l2"] is not None,
        "complete_cutover_parity": bool(
            not null_exceptions
            and not null_refusals
            and full_storage_scope
            and business_complete
            and from_export_dir is None
            and include_shadow
            and include_l2
            and result["shadow"] is not None
            and result["l2"] is not None
        ),
    }
    result["shadow_effects_path"] = (
        result["shadow"].get("shadow_effects_path")
        if isinstance(result["shadow"], dict)
        else None
    )
    result["success"] = all_ok
    result["ok"] = all_ok
    return result


# ==============================================================================
# Phase 3: Pre-Seal Lag Check + Dual-Baseline Cutover Capture + T0 Rehearsal + Pure-FS Check
# ==============================================================================


def _compare_effects_chains(
    live_chains: Mapping[tuple[str, str], List[Dict[str, Any]]],
    target_chains: Mapping[tuple[str, str], List[Dict[str, Any]]],
    *,
    source: str,
) -> List[Dict[str, Any]]:
    """Compare live effect chains against a target (shadow or isolated rescan) snapshot."""
    lag_items: List[Dict[str, Any]] = []
    all_keys = sorted(set(live_chains) | set(target_chains))
    for key in all_keys:
        live_chain = live_chains.get(key)
        target_chain = target_chains.get(key)
        if live_chain is None and target_chain is not None:
            latest = target_chain[-1]
            lag_items.append({
                "source": source,
                "effect_kind": key[0],
                "record_id": key[1],
                "reason": "ADDED_IN_SHADOW",
                "shadow_version": latest["version"],
                "shadow_state": latest["state"],
                "shadow_deleted": latest["deleted"],
            })
            continue
        if live_chain is not None and target_chain is None:
            latest = live_chain[-1]
            lag_items.append({
                "source": source,
                "effect_kind": key[0],
                "record_id": key[1],
                "reason": "MISSING_IN_SHADOW",
                "live_version": latest["version"],
                "live_state": latest["state"],
            })
            continue
        assert live_chain is not None and target_chain is not None
        live_latest = live_chain[-1]
        target_latest = target_chain[-1]
        if target_latest["version"] > live_latest["version"]:
            reason = (
                "DELETED_AFTER_LAST_SCAN"
                if target_latest["deleted"] and not live_latest["deleted"]
                else "VERSION_LAG"
            )
            lag_items.append({
                "source": source,
                "effect_kind": key[0],
                "record_id": key[1],
                "reason": reason,
                "live_version": live_latest["version"],
                "shadow_version": target_latest["version"],
                "live_state": live_latest["state"],
                "shadow_state": target_latest["state"],
                "live_deleted": live_latest["deleted"],
                "shadow_deleted": target_latest["deleted"],
            })
        elif (
            live_latest["version"] != target_latest["version"]
            or live_latest["state"] != target_latest["state"]
            or live_latest["mode"] != target_latest["mode"]
            or live_latest["source_hash"] != target_latest["source_hash"]
            or live_latest["deleted"] != target_latest["deleted"]
        ):
            lag_items.append({
                "source": source,
                "effect_kind": key[0],
                "record_id": key[1],
                "reason": "STATE_OR_HASH_LAG",
                "live": {
                    "version": live_latest["version"],
                    "state": live_latest["state"],
                    "mode": live_latest["mode"],
                    "source_hash": live_latest["source_hash"],
                    "deleted": live_latest["deleted"],
                },
                "shadow": {
                    "version": target_latest["version"],
                    "state": target_latest["state"],
                    "mode": target_latest["mode"],
                    "source_hash": target_latest["source_hash"],
                    "deleted": target_latest["deleted"],
                },
            })
    return lag_items


def _run_isolated_live_effects_rescan(
    *,
    live_portfolio_db_path: Path,
    live_effects_db_path: Path,
    live_operation_db_path: Optional[Path],
    live_data_dir: Optional[Path],
    cutover_date: str,
    calendar: Optional[Any],
) -> Dict[tuple[str, str], List[Dict[str, Any]]]:
    """Rescan live portfolio.sqlite3 against an isolated copy of live cash_flow_effects.sqlite3.

    Never writes to or mutates any live database file.
    """
    with tempfile.TemporaryDirectory(prefix="pm_cutover_live_rescan_") as tmp_dir_str:
        iso_dir = Path(tmp_dir_str)
        iso_eff, _iso_op = _copy_workflow_state_to_isolated_dir(
            iso_dir,
            effects_db_path=live_effects_db_path,
            operation_db_path=live_operation_db_path,
            data_dir=live_data_dir,
        )
        assert iso_eff is not None
        iso_portfolio = iso_dir / "portfolio.sqlite3"
        _sqlite_backup_file(live_portfolio_db_path, iso_portfolio)
        os.chmod(iso_portfolio, 0o600)
        os.chmod(iso_eff, 0o600)

        frozen_calendar = _freeze_parity_calendar(calendar)
        with _isolated_data_dir_env(
            iso_dir,
            sqlite_path=iso_portfolio,
            effects_db_path=iso_eff,
            cutover_date=cutover_date,
            storage_backend="sqlite",
        ):
            sqlite_storage = SqliteStorage(db_path=iso_portfolio, data_dir=iso_dir)
            iso_store = CashFlowEffectStore(iso_eff, data_dir=iso_dir)
            CashFlowEffectService(
                storage=sqlite_storage,
                store=iso_store,
                calendar=frozen_calendar,
                futu_provider_factory=_forbid_futu_provider,
            ).scan(enqueue_receipts=False)

        return _read_effects_snapshot(iso_eff)


def _verify_shadow_binding(
    shadow_path: Path,
    *,
    shadow_chains: Mapping[tuple[str, str], List[Dict[str, Any]]],
    live_effects_database_id: str,
    live_portfolio_digests: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Verify shadow effects DB provenance binding against live effects & portfolio DB (closes R01)."""
    conn = _open_readonly(shadow_path)
    try:
        meta = {
            str(r["key"]): str(r["value"])
            for r in conn.execute("SELECT key, value FROM effect_meta").fetchall()
        }
    finally:
        conn.close()

    version = meta.get("shadow_scan_binding_version")
    binding_raw = meta.get("shadow_binding_json")
    binding_sha = meta.get("shadow_binding_sha256")
    if version != SHADOW_BINDING_VERSION or not binding_raw or not binding_sha:
        raise MigrationError(
            "shadow_effects_db_path lacks valid shadow scan provenance binding "
            "(re-run parity-check with --shadow-effects-out against the current portfolio.sqlite3)",
            code="STALE_SHADOW_EFFECTS_DB",
            details={
                "shadow_effects_db_path": str(shadow_path),
                "binding_version": version,
            },
        )
    actual_binding_sha = hashlib.sha256(binding_raw.encode("utf-8")).hexdigest()
    if actual_binding_sha != binding_sha:
        raise MigrationError(
            "shadow_effects_db_path provenance binding digest mismatch (tampered shadow DB)",
            code="STALE_SHADOW_EFFECTS_DB",
            details={
                "expected_sha256": binding_sha,
                "actual_sha256": actual_binding_sha,
            },
        )
    try:
        binding = json.loads(binding_raw)
        if not isinstance(binding, dict):
            raise ValueError("shadow_binding_json must decode to an object")
    except (json.JSONDecodeError, ValueError) as exc:
        raise MigrationError(
            f"corrupt shadow_binding_json in shadow_effects_db_path: {exc}",
            code="STALE_SHADOW_EFFECTS_DB",
        ) from exc

    if binding.get("complete_account_scope") is False:
        raise MigrationError(
            "business-scoped shadow is not full-storage cutover evidence",
            code="SCOPED_SHADOW_NOT_CUTOVER_READY",
        )
    mismatches: Dict[str, Dict[str, Any]] = {}
    actual_chains_digest = _effects_chains_digest(shadow_chains)
    if binding.get("shadow_chains_digest") != actual_chains_digest:
        mismatches["shadow_chains_digest"] = {
            "bound": binding.get("shadow_chains_digest"),
            "actual": actual_chains_digest,
        }
    if binding.get("effects_database_id") != live_effects_database_id:
        mismatches["effects_database_id"] = {
            "bound": binding.get("effects_database_id"),
            "live": live_effects_database_id,
        }
    if live_portfolio_digests is not None:
        for field_name in (
            "portfolio_database_id",
            "import_manifest_sha256",
            "cash_flow_digest",
            "holdings_cash_digest",
        ):
            if binding.get(field_name) != live_portfolio_digests.get(field_name):
                mismatches[field_name] = {
                    "bound": binding.get(field_name),
                    "live": live_portfolio_digests.get(field_name),
                }
    if mismatches:
        raise MigrationError(
            "shadow_effects_db_path does not match current live portfolio/effects database "
            "(stale or forged shadow DB); re-run parity-check --shadow-effects-out on the current "
            "imported portfolio.sqlite3",
            code="STALE_SHADOW_EFFECTS_DB",
            details={"mismatches": mismatches},
        )
    return binding


def check_effects_scan_lag(
    *,
    live_effects_db_path: Path | str,
    shadow_effects_db_path: Path | str,
    live_portfolio_db_path: Optional[Path | str] = None,
    live_operation_db_path: Optional[Path | str] = None,
    live_data_dir: Optional[Path | str] = None,
    calendar: Optional[Any] = None,
) -> Dict[str, Any]:
    """Compare official cash_flow_effects.sqlite3 vs Phase 1 shadow scan & live rescan read-only (closes G05 & R01).

    Detects:
      - Any lag where a Feishu/SQLite row was added, changed, or deleted after the last scheduled
        official scan (both vs the supplied shadow DB AND via an isolated rescan of current live
        ``portfolio.sqlite3`` when provided).
      - Forged ``previous_source_hash`` chains fail-closed.
      - Stale, unbound, or cross-import ``shadow_effects_db_path`` fail-closed via provenance binding.
    """
    live_path = Path(live_effects_db_path).expanduser().resolve()
    shadow_path = Path(shadow_effects_db_path).expanduser().resolve()
    if live_path == shadow_path:
        raise MigrationError(
            f"shadow_effects_db_path must not alias live cash_flow_effects.sqlite3 (self-comparison forbidden): {shadow_path}",
            code="SHADOW_SELF_COMPARISON_FORBIDDEN",
        )
    if not live_path.is_file():
        raise MigrationError(
            f"live cash_flow_effects.sqlite3 not found: {live_path}",
            code="MISSING_EFFECTS_DB",
        )
    if not shadow_path.is_file():
        raise MigrationError(
            f"shadow cash_flow_effects.sqlite3 not found: {shadow_path}",
            code="MISSING_EFFECTS_DB",
        )
    try:
        if os.path.samefile(live_path, shadow_path):
            raise MigrationError(
                f"shadow_effects_db_path references the same file as live cash_flow_effects.sqlite3: {shadow_path}",
                code="SHADOW_SELF_COMPARISON_FORBIDDEN",
            )
    except OSError:
        pass

    live_meta_conn = _open_readonly(live_path)
    try:
        _verify_sqlite_pragmas(live_meta_conn, "cash_flow_effects.sqlite3")
        live_effects_meta = verify_effects_schema_readonly(
            live_meta_conn,
            label="cash_flow_effects.sqlite3",
        )
    finally:
        live_meta_conn.close()

    shadow_meta_conn = _open_readonly(shadow_path)
    try:
        _verify_sqlite_pragmas(shadow_meta_conn, "shadow_effects.sqlite3")
        verify_effects_schema_readonly(shadow_meta_conn, label="shadow_effects.sqlite3")
    finally:
        shadow_meta_conn.close()

    live_chains = _read_effects_snapshot(live_path)
    shadow_chains = _read_effects_snapshot(shadow_path)

    lag_items: List[Dict[str, Any]] = _compare_effects_chains(
        live_chains,
        shadow_chains,
        source="shadow_db",
    )

    resolved_portfolio: Optional[Path] = None
    live_portfolio_digests: Optional[Dict[str, str]] = None
    live_rescan_chains: Optional[Dict[tuple[str, str], List[Dict[str, Any]]]] = None
    if live_portfolio_db_path is not None:
        resolved_portfolio = Path(live_portfolio_db_path).expanduser().resolve()
        if not resolved_portfolio.is_file():
            raise MigrationError(
                f"live portfolio.sqlite3 not found for lag verification: {resolved_portfolio}",
                code="MISSING_LIVE_DB",
            )
        resolved_op = (
            Path(live_operation_db_path).expanduser().resolve()
            if live_operation_db_path is not None
            else None
        )
        resolved_dir = (
            Path(live_data_dir).expanduser().resolve()
            if live_data_dir is not None
            else resolved_portfolio.parent
        )
        live_portfolio_digests = _compute_portfolio_effects_input_digests(resolved_portfolio)
        live_rescan_chains = _run_isolated_live_effects_rescan(
            live_portfolio_db_path=resolved_portfolio,
            live_effects_db_path=live_path,
            live_operation_db_path=resolved_op,
            live_data_dir=resolved_dir,
            cutover_date=str(live_effects_meta["cutover_date"]),
            calendar=calendar,
        )
        rescan_lag_items = _compare_effects_chains(
            live_chains,
            live_rescan_chains,
            source="live_rescan",
        )
        seen_lag_keys = {(item["effect_kind"], item["record_id"], item["reason"]) for item in lag_items}
        for item in rescan_lag_items:
            sig = (item["effect_kind"], item["record_id"], item["reason"])
            if sig not in seen_lag_keys:
                lag_items.append(item)
                seen_lag_keys.add(sig)

    ok = len(lag_items) == 0
    if not ok:
        return {
            "success": False,
            "ok": False,
            "code": "EFFECTS_SCAN_LAG_DETECTED",
            "lag_count": len(lag_items),
            "lag_items": lag_items,
            "live_rescan_checked": live_rescan_chains is not None,
            "remediation": (
                "Cutover aborted cleanly in T0 (zero writes). Return to the Feishu backend, "
                "run `pm cash-flow effects scan`, resolve any pending items, and re-enter cutover."
            ),
        }

    binding = _verify_shadow_binding(
        shadow_path,
        shadow_chains=shadow_chains,
        live_effects_database_id=str(live_effects_meta["database_id"]),
        live_portfolio_digests=live_portfolio_digests,
    )
    if live_rescan_chains is not None and _effects_chains_digest(
        live_rescan_chains,
        include_effect_id=False,
    ) != _effects_chains_digest(
        shadow_chains,
        include_effect_id=False,
    ):
        raise MigrationError(
            "shadow_effects_db_path effect chains diverge from isolated live portfolio rescan",
            code="STALE_SHADOW_EFFECTS_DB",
        )

    return {
        "success": True,
        "ok": True,
        "code": None,
        "lag_count": 0,
        "lag_items": [],
        "live_rescan_checked": live_rescan_chains is not None,
        "shadow_binding_verified": True,
        "shadow_binding": binding,
        "remediation": None,
    }


def sample_live_target_snapshot(data_dir: Path | str) -> Dict[str, Any]:
    """Pure OS filesystem snapshot (stat + SHA-256) of live target DBs, WAL/SHM, and JSONL.

    NEVER calls ``sqlite3.connect`` (closes H02 & I03).
    """
    resolved = Path(data_dir).expanduser().resolve()
    files: Dict[str, Dict[str, Any]] = {}
    for rel_name in LIVE_TARGET_TRACKED_FILES:
        candidate = resolved / rel_name
        if candidate.is_file():
            sha, size = _sha256_file(candidate)
            files[rel_name] = {
                "present": True,
                "size_bytes": size,
                "sha256": sha,
            }
        else:
            files[rel_name] = {
                "present": False,
                "size_bytes": None,
                "sha256": None,
            }
    return {
        "data_dir": str(resolved),
        "captured_at_utc": utc_now_iso(),
        "files": files,
    }


def _verify_live_cutover_config(resolved_data: Path) -> Dict[str, Any]:
    """Verify active runtime config & config doctor BEFORE cutover baseline sampling (v7 §6.5).

    Must be called inside ``host_quiesce_exclusive(resolved_data)`` and BEFORE
    ``sample_live_target_snapshot``. Closes all read-only connections before returning.
    """
    try:
        backend = config.get_storage_backend()
    except ValueError as exc:
        raise MigrationError(
            f"invalid storage.backend configuration: {exc}",
            code="INVALID_STORAGE_BACKEND",
        ) from exc
    if backend != "sqlite":
        raise MigrationError(
            f"cutover-baseline requires active storage.backend='sqlite', got {backend!r}",
            code="INVALID_STORAGE_BACKEND",
            details={"storage_backend": backend},
        )

    doctor = config.validate_deploy_config()
    if not doctor.get("success"):
        raise MigrationError(
            "config doctor preflight failed before cutover baseline sampling",
            code="CONFIG_DOCTOR_FAILED",
            details={"config_doctor": doctor},
        )

    configured_data_dir = config.get_data_dir().resolve()
    configured_portfolio = config.get_sqlite_db_path().resolve()
    configured_effects = CashFlowEffectStore.resolve_db_path().resolve()
    configured_operation = OperationStateStore.resolve_db_path().resolve()

    expected_portfolio = (resolved_data / "portfolio.sqlite3").resolve()
    expected_effects = (resolved_data / "cash_flow_effects.sqlite3").resolve()
    expected_operation = (resolved_data / "pm_operation_state.sqlite3").resolve()

    mismatches: Dict[str, Dict[str, str]] = {}
    if configured_data_dir != resolved_data:
        mismatches["data_dir"] = {
            "configured": str(configured_data_dir),
            "expected": str(resolved_data),
        }
    if configured_portfolio != expected_portfolio:
        mismatches["portfolio.sqlite3"] = {
            "configured": str(configured_portfolio),
            "expected": str(expected_portfolio),
        }
    if configured_effects != expected_effects:
        mismatches["cash_flow_effects.sqlite3"] = {
            "configured": str(configured_effects),
            "expected": str(expected_effects),
        }
    if configured_operation != expected_operation:
        mismatches["pm_operation_state.sqlite3"] = {
            "configured": str(configured_operation),
            "expected": str(expected_operation),
        }
    if mismatches:
        raise MigrationError(
            "active runtime database configuration deviates from standard data_dir layout; "
            "refusing to sample cutover baseline",
            code="CONFIG_PATH_MISMATCH",
            details={"mismatches": mismatches},
        )

    for label, db_path in (
        ("portfolio.sqlite3", expected_portfolio),
        ("cash_flow_effects.sqlite3", expected_effects),
        ("pm_operation_state.sqlite3", expected_operation),
    ):
        if not db_path.is_file():
            raise MigrationError(
                f"configured live {label} does not exist: {db_path}",
                code="MISSING_LIVE_DB",
                details={"database": label, "path": str(db_path)},
            )

    configured_cutover_raw = config.get("cash_flow.effects.cutover_date")
    configured_cutover = str(configured_cutover_raw).strip() if configured_cutover_raw is not None else ""
    eff_conn = _open_readonly(expected_effects)
    try:
        effects_meta = verify_effects_schema_readonly(eff_conn, label="cash_flow_effects.sqlite3")
        db_cutover = str(effects_meta["cutover_date"])
    finally:
        eff_conn.close()
    if not configured_cutover or configured_cutover != db_cutover:
        raise MigrationError(
            f"configured cash_flow.effects.cutover_date ({configured_cutover!r}) does not match "
            f"live cash_flow_effects.sqlite3 cutover_date ({db_cutover!r})",
            code="CUTOVER_DATE_MISMATCH",
            details={"configured_cutover_date": configured_cutover or None, "db_cutover_date": db_cutover},
        )

    return {
        "storage_backend": backend,
        "config_doctor_ok": True,
        "data_dir": str(resolved_data),
        "portfolio_db_path": str(expected_portfolio),
        "effects_db_path": str(expected_effects),
        "operation_db_path": str(expected_operation),
        "cutover_date": db_cutover,
    }


def _pre_sampling_readonly_verify_live_targets(data_dir: Path) -> Dict[str, Any]:
    """Verify live target DBs read-only BEFORE sampling live_target_snapshot, then close all handles."""
    portfolio_path = data_dir / "portfolio.sqlite3"
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    operation_path = data_dir / "pm_operation_state.sqlite3"

    portfolio_info = verify_schema_readonly(portfolio_path)
    if portfolio_info["write_seq"] != 0:
        raise MigrationError(
            f"live portfolio.sqlite3 write_seq must be 0 at T0 cutover, got {portfolio_info['write_seq']}",
            code="LIVE_WRITE_SEQ_NONZERO",
        )

    eff_conn = _open_readonly(effects_path)
    try:
        _verify_sqlite_pragmas(eff_conn, "cash_flow_effects.sqlite3")
        effects_meta = verify_effects_schema_readonly(eff_conn, label="cash_flow_effects.sqlite3")
    finally:
        eff_conn.close()

    op_conn = _open_readonly(operation_path)
    try:
        _verify_sqlite_pragmas(op_conn, "pm_operation_state.sqlite3")
        verify_operation_state_schema_readonly(op_conn, label="pm_operation_state.sqlite3")
    finally:
        op_conn.close()

    return {
        "portfolio": portfolio_info,
        "effects": effects_meta,
    }


def verify_cutover_t0_baseline(baseline_path: Path | str) -> Dict[str, Any]:
    """Pure-filesystem T0 pre-unfreeze verification (closes H02 & I03).

    NEVER calls ``sqlite3.connect`` against either the live target directory or the recovery set.
    Separately checks:
      1. ``recovery_set``: ``manifest.json`` SHA-256 == ``recovery_set.manifest_sha256``,
         every file declared in ``manifest.json`` matches its declared SHA-256 & size,
         and no undeclared extra files exist inside ``recovery_set.dir``.
      2. ``live_target_snapshot``: pure OS file stat + SHA-256 of the 3 live DBs, 6 WAL/SHM
         sidecars, and ``compensation_tasks.jsonl`` match 100% against the sampled baseline.
    """
    bpath = Path(baseline_path).expanduser().resolve()
    if not bpath.is_file():
        raise MigrationError(f"cutover baseline not found: {bpath}", code="INVALID_BASELINE")
    try:
        baseline = json.loads(bpath.read_text(encoding="utf-8"))
        if not isinstance(baseline, dict):
            raise ValueError("baseline must be a JSON object")
    except (json.JSONDecodeError, ValueError) as exc:
        raise MigrationError(f"corrupt cutover baseline JSON: {exc}", code="INVALID_BASELINE") from exc

    if baseline.get("baseline_version") != CUTOVER_BASELINE_VERSION:
        raise MigrationError(
            f"unsupported baseline_version: {baseline.get('baseline_version')!r}",
            code="INVALID_BASELINE",
        )

    rec_spec = baseline.get("recovery_set")
    live_spec = baseline.get("live_target_snapshot")
    if not isinstance(rec_spec, Mapping) or not isinstance(live_spec, Mapping):
        raise MigrationError("baseline missing recovery_set or live_target_snapshot", code="INVALID_BASELINE")

    # 1. Pure-FS verification of immutable recovery_set via manifest.json SHA-256
    rec_dir = Path(str(rec_spec.get("dir") or "")).expanduser().resolve()
    expected_manifest_sha = str(rec_spec.get("manifest_sha256") or "").strip().lower()
    if not _is_sha256_hex(expected_manifest_sha):
        raise MigrationError("baseline recovery_set lacks valid manifest_sha256", code="INVALID_BASELINE")
    manifest_path = rec_dir / "manifest.json"
    if not manifest_path.is_file():
        raise MigrationError(
            f"recovery set manifest.json missing: {manifest_path}",
            code="RECOVERY_SET_TAMPERED",
        )
    raw_manifest_bytes = manifest_path.read_bytes()
    actual_manifest_sha = hashlib.sha256(raw_manifest_bytes).hexdigest()
    if actual_manifest_sha != expected_manifest_sha:
        raise MigrationError(
            f"recovery set manifest.json sha256 mismatch: expected={expected_manifest_sha}, actual={actual_manifest_sha}",
            code="RECOVERY_SET_TAMPERED",
        )
    try:
        manifest = json.loads(raw_manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrationError(f"corrupt recovery set manifest.json: {exc}", code="RECOVERY_SET_TAMPERED") from exc

    if manifest.get("manifest_version") != MANIFEST_VERSION:
        raise MigrationError("unexpected manifest_version in recovery set", code="RECOVERY_SET_TAMPERED")
    files_spec = manifest.get("files")
    if not isinstance(files_spec, Mapping):
        raise MigrationError("invalid files map in manifest.json", code="RECOVERY_SET_TAMPERED")
    for req_db in REQUIRED_RECOVERY_DBS:
        if req_db not in files_spec:
            raise MigrationError(f"recovery set manifest omits {req_db}", code="RECOVERY_SET_TAMPERED")

    declared_paths: set[str] = set()
    for rel_path, entry in files_spec.items():
        if not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/") or ".." in Path(rel_path).parts:
            raise MigrationError(f"illegal path in recovery manifest: {rel_path!r}", code="RECOVERY_SET_TAMPERED")
        candidate = (rec_dir / rel_path).resolve()
        try:
            candidate.relative_to(rec_dir)
        except ValueError as exc:
            raise MigrationError(f"recovery path escapes bundle root: {rel_path}", code="RECOVERY_SET_TAMPERED") from exc
        if not candidate.is_file():
            raise MigrationError(f"recovery set file missing: {rel_path}", code="RECOVERY_SET_TAMPERED")
        actual_sha, actual_size = _sha256_file(candidate)
        if actual_sha != entry.get("sha256") or actual_size != entry.get("size_bytes"):
            raise MigrationError(
                f"recovery set file tampered: {rel_path}",
                code="RECOVERY_SET_TAMPERED",
            )
        declared_paths.add(rel_path)

    actual_bundle_paths = {
        p.relative_to(rec_dir).as_posix()
        for p in rec_dir.rglob("*")
        if p.is_file() and p.relative_to(rec_dir).as_posix() != "manifest.json"
    }
    extra_bundle = sorted(actual_bundle_paths - declared_paths)
    if extra_bundle:
        raise MigrationError(
            f"unexpected undeclared file(s) in recovery set: {extra_bundle}",
            code="RECOVERY_SET_TAMPERED",
        )

    # 2. Pure-FS verification of live_target_snapshot (NEVER comparing against backup copies!)
    live_dir = Path(str(live_spec.get("data_dir") or "")).expanduser().resolve()
    expected_live_files = live_spec.get("files")
    if not isinstance(expected_live_files, Mapping):
        raise MigrationError("baseline live_target_snapshot missing files map", code="INVALID_BASELINE")
    current_live = sample_live_target_snapshot(live_dir)
    live_mismatches: List[Dict[str, Any]] = []
    for rel_name in LIVE_TARGET_TRACKED_FILES:
        exp_entry = expected_live_files.get(rel_name)
        cur_entry = current_live["files"].get(rel_name)
        if exp_entry != cur_entry:
            live_mismatches.append({
                "file": rel_name,
                "expected": exp_entry,
                "actual": cur_entry,
            })
    if live_mismatches:
        raise MigrationError(
            f"live target directory changed after T0 baseline sampling ({len(live_mismatches)} file(s)): "
            + ", ".join(item["file"] for item in live_mismatches),
            code="LIVE_TARGET_MODIFIED",
            details={"mismatches": live_mismatches},
        )

    return {
        "success": True,
        "ok": True,
        "pure_filesystem_only": True,
        "recovery_set_verified": True,
        "live_target_verified": True,
        "recovery_dir": str(rec_dir),
        "manifest_sha256": actual_manifest_sha,
        "live_data_dir": str(live_dir),
        "checked_live_files": list(LIVE_TARGET_TRACKED_FILES),
    }


def run_t0_isolated_rehearsal(
    *,
    baseline_path: Path | str,
    accounts: Sequence[str],
    nav_date: Optional[str] = None,
    price_fetcher: Any = None,
    calendar: Optional[BusinessCalendarService] = None,
    force_non_business_day: bool = True,
    post_copy_hook: Optional[Callable[[Path], None]] = None,
) -> Dict[str, Any]:
    """Run T0 business rehearsal (daily-job dry-run) strictly on an isolated copy of recovery_set.

    Never opens any SQLite connection on the live target directory and never contends on
    live ``host-quiesce.lock LOCK_EX`` (closes G04 & I03).
    """
    from src.app.daily_nav_job_service import DailyNavJobService
    from src.portfolio import PortfolioManager

    bpath = Path(baseline_path).expanduser().resolve()
    baseline = json.loads(bpath.read_text(encoding="utf-8"))
    rec_dir = Path(str(baseline["recovery_set"]["dir"])).expanduser().resolve()
    manifest_path = rec_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cutover_date = str(manifest.get("effects_cutover_date") or "")

    target_accounts = list(dict.fromkeys(str(a).strip().lower() for a in accounts if str(a).strip()))
    if not target_accounts:
        raise ValueError("T0 isolated rehearsal requires at least one account")

    with tempfile.TemporaryDirectory(prefix="pm_t0_rehearsal_") as tmp_dir_str:
        iso_dir = Path(tmp_dir_str)
        for rel_path in sorted((manifest.get("files") or {}).keys()):
            src = rec_dir / rel_path
            dst = iso_dir / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            if dst.suffix == ".sqlite3":
                os.chmod(dst, 0o600)

        if callable(post_copy_hook):
            post_copy_hook(iso_dir)

        iso_portfolio = iso_dir / "portfolio.sqlite3"
        iso_effects = iso_dir / "cash_flow_effects.sqlite3"

        with _isolated_data_dir_env(
            iso_dir,
            sqlite_path=iso_portfolio,
            effects_db_path=iso_effects,
            cutover_date=cutover_date or None,
            storage_backend="sqlite",
        ):
            storage = SqliteStorage(db_path=iso_portfolio, data_dir=iso_dir)
            portfolio = PortfolioManager(storage, price_fetcher=price_fetcher)
            job = DailyNavJobService(
                storage=storage,
                portfolio=portfolio,
                default_account=target_accounts[0],
                calendar=_freeze_parity_calendar(calendar),
                valuation_evidence_store=NavValuationEvidenceStore(
                    root=iso_dir / "nav_valuation_evidence"
                ),
            )
            job_result = job.run(
                accounts=target_accounts,
                nav_date=nav_date,
                dry_run=True,
                confirm=False,
                force_non_business_day=force_non_business_day,
            )

    items = list(job_result.get("items") or [])
    calculated_accounts: List[str] = []
    skipped_accounts: List[str] = []
    issues: List[Dict[str, Any]] = []

    if job_result.get("success") is not True:
        issues.append({
            "reason": "daily_job_failed",
            "status": job_result.get("status"),
            "error": job_result.get("error"),
        })

    actual_account_set = {str(item.get("account") or "") for item in items}
    expected_account_set = set(target_accounts)
    if len(items) != len(target_accounts) or actual_account_set != expected_account_set:
        issues.append({
            "reason": "account_set_mismatch",
            "expected": target_accounts,
            "actual": sorted(actual_account_set),
        })

    for item in items:
        acc = str(item.get("account") or "")
        status = str(item.get("status") or "")
        if status == "skipped_existing_nav":
            skipped_accounts.append(acc)
            issues.append({
                "account": acc,
                "reason": "skipped_existing_nav",
                "message": (
                    f"account {acc!r} already has finalized NAV on {nav_date!r}; "
                    "select a non-finalized calculable rehearsal_nav_date so isolated T0 "
                    "rehearsal proves actual dry_run NAV calculation"
                ),
            })
            continue
        if item.get("success") is not True or status != "dry_run":
            issues.append({
                "account": acc,
                "reason": "rehearsal_not_calculated",
                "status": status,
                "error": item.get("error"),
            })
            continue
        metrics = _extract_nav_metrics_for_parity(item)
        missing_metrics = [
            m for m in ("total_value", "nav", "shares", "snapshot_plan_digest")
            if metrics.get(m) is None
        ]
        if missing_metrics:
            issues.append({
                "account": acc,
                "reason": "missing_calculated_metrics",
                "missing": missing_metrics,
            })
            continue
        calculated_accounts.append(acc)

    rehearsal_ok = bool(
        job_result.get("success") is True
        and len(issues) == 0
        and len(skipped_accounts) == 0
        and set(calculated_accounts) == expected_account_set
    )
    remediation: Optional[str] = None
    if not rehearsal_ok:
        if skipped_accounts:
            remediation = (
                f"Account(s) {skipped_accounts} returned skipped_existing_nav on {nav_date!r}; "
                "choose a non-finalized calculable --rehearsal-nav-date so every rehearsal "
                "account executes actual dry_run NAV calculation."
            )
        else:
            remediation = (
                "Isolated T0 rehearsal failed to execute actual dry_run NAV calculation for "
                "all requested accounts; inspect daily_job items before cutover."
            )

    return {
        "success": rehearsal_ok,
        "ok": rehearsal_ok,
        "isolated_rehearsal": True,
        "accounts": target_accounts,
        "calculated_accounts": calculated_accounts,
        "skipped_accounts": skipped_accounts,
        "issues": issues,
        "remediation": remediation,
        "nav_date": nav_date,
        "daily_job": job_result,
    }


def prepare_cutover_baseline(
    *,
    recovery_dir: Path | str,
    baseline_out: Path | str,
    data_dir: Optional[Path | str] = None,
    quiesce_mode: str = "maintenance",
    timeout: float = 30.0,
    shadow_effects_db_path: Optional[Path | str] = None,
    rehearsal_accounts: Optional[Sequence[str]] = None,
    rehearsal_nav_date: Optional[str] = None,
    price_fetcher: Any = None,
    calendar: Optional[BusinessCalendarService] = None,
    pre_unfreeze_hook: Optional[Callable[[Path, Path, Path], None]] = None,
) -> Dict[str, Any]:
    """Execute the complete Phase 3 critical section under a single continuous LOCK_EX.

    Strict ordering (v7 §6.5, closing G04, G05, H02 & I03):
      1. Validate required inputs (independent ``shadow_effects_db_path`` and ``rehearsal_accounts``).
      2. Acquire ``host_quiesce_exclusive(data_dir)`` (LOCK_EX) and hold continuously until end.
      3. Run live runtime config preflight (``config doctor``, backend='sqlite', actual 3-DB paths,
         and ``cutover_date`` alignment) inside LOCK_EX.
      4. Run mandatory official-DB vs independent shadow-scan lag check INSIDE LOCK_EX
         (rejects self-comparison, lag, or forged chains cleanly before creating recovery_dir).
      5. Run ``backup_consistent_recovery`` into immutable ``recovery_dir``.
      6. Run pre-sampling read-only checks on live target DBs and close ALL live handles.
      7. Sample ``live_target_snapshot`` (pure FS) and write ``cutover_baseline.json`` with
         strictly separated ``recovery_set`` & ``live_target_snapshot`` sections.
      8. NEVER open any SQLite connection on live target directory after sampling.
      9. Run mandatory ``run_t0_isolated_rehearsal`` on a temp copy of ``recovery_dir`` while
         LOCK_EX is still held on live ``data_dir``.
     10. Run ``verify_cutover_t0_baseline`` (pure FS check) before releasing LOCK_EX.
    """
    validated_timeout = validate_quiesce_timeout(timeout)
    assert validated_timeout is not None
    resolved_data = (
        Path(data_dir).expanduser().resolve()
        if data_dir is not None
        else config.get_data_dir().resolve()
    )
    resolved_baseline = Path(baseline_out).expanduser()
    if not resolved_baseline.is_absolute():
        resolved_baseline = Path.cwd() / resolved_baseline
    if resolved_baseline.is_symlink() or resolved_baseline.exists():
        raise MigrationError(
            f"cutover baseline output already exists: {resolved_baseline}",
            code="TARGET_ALREADY_EXISTS",
        )
    if shadow_effects_db_path is None:
        raise MigrationError(
            "cutover-baseline requires an independent shadow_effects_db_path for pre-seal lag check (v7 §6.5)",
            code="MISSING_SHADOW_EFFECTS_DB",
        )
    target_rehearsal_accounts = list(
        dict.fromkeys(
            str(a).strip().lower() for a in (rehearsal_accounts or ()) if str(a).strip()
        )
    )
    if not target_rehearsal_accounts:
        raise MigrationError(
            "cutover-baseline requires rehearsal_accounts for mandatory isolated T0 rehearsal (v7 §6.5)",
            code="MISSING_REHEARSAL_ACCOUNTS",
        )
    if rehearsal_nav_date is not None and str(rehearsal_nav_date).strip() != "auto":
        rehearsal_nav_date = _validate_iso_date_arg(
            str(rehearsal_nav_date),
            label="rehearsal_nav_date",
        )

    frozen_calendar = _freeze_parity_calendar(calendar)

    with host_quiesce_exclusive(data_dir=resolved_data, timeout=validated_timeout):
        # Step 1: Verify active runtime config, config doctor, actual 3-DB paths, and cutover_date.
        config_preflight = _verify_live_cutover_config(resolved_data)

        # Step 2: Mandatory pre-seal lag check + isolated live portfolio rescan + shadow binding
        # INSIDE continuous LOCK_EX (closes TOCTOU gap & stale shadow DB R01).
        lag_check = check_effects_scan_lag(
            live_effects_db_path=resolved_data / "cash_flow_effects.sqlite3",
            shadow_effects_db_path=shadow_effects_db_path,
            live_portfolio_db_path=resolved_data / "portfolio.sqlite3",
            live_operation_db_path=resolved_data / "pm_operation_state.sqlite3",
            live_data_dir=resolved_data,
            calendar=frozen_calendar,
        )
        if not lag_check["ok"]:
            raise MigrationError(
                f"effects scan lag detected ({lag_check['lag_count']} item(s)); cutover aborted in T0",
                code="EFFECTS_SCAN_LAG_DETECTED",
                details=lag_check,
            )

        # Step 3: Capture immutable consistent recovery set for the verified live DB paths.
        backup_result = backup_consistent_recovery(
            out_dir=recovery_dir,
            data_dir=resolved_data,
            db_path=resolved_data / "portfolio.sqlite3",
            effects_db_path=resolved_data / "cash_flow_effects.sqlite3",
            operation_db_path=resolved_data / "pm_operation_state.sqlite3",
            quiesce_mode=quiesce_mode,
            timeout=validated_timeout,
        )
        resolved_recovery = Path(backup_result["out_dir"]).resolve()

        # Step 4: Pre-sampling RO verification of live targets, then close ALL connections (I03)
        pre_sampling_check = _pre_sampling_readonly_verify_live_targets(resolved_data)

        # Step 5: Sample live target original files AFTER all live DB connections are closed (H02 & I03)
        live_snapshot = sample_live_target_snapshot(resolved_data)
        baseline_payload = {
            "baseline_version": CUTOVER_BASELINE_VERSION,
            "created_at_utc": utc_now_iso(),
            "recovery_set": {
                "dir": str(resolved_recovery),
                "manifest_path": backup_result["manifest_path"],
                "manifest_sha256": backup_result["manifest_sha256"],
                "portfolio_write_seq": backup_result["portfolio_write_seq"],
                "portfolio_database_id": backup_result["verification"]["portfolio"]["database_id"],
                "effects_database_id": backup_result["verification"]["effects_database_id"],
                "effects_cutover_date": backup_result["verification"]["effects_cutover_date"],
            },
            "live_target_snapshot": live_snapshot,
        }
        resolved_baseline.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = (
            json.dumps(baseline_payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
            + b"\n"
        )
        fd = os.open(resolved_baseline, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw_bytes)
            handle.flush()
            os.fsync(handle.fileno())

        # Step 6: Mandatory isolated T0 rehearsal on temp copy of recovery_dir (live DBs NEVER opened!)
        try:
            rehearsal_result = run_t0_isolated_rehearsal(
                baseline_path=resolved_baseline,
                accounts=target_rehearsal_accounts,
                nav_date=rehearsal_nav_date,
                price_fetcher=price_fetcher,
                calendar=frozen_calendar,
            )
        except Exception:
            resolved_baseline.unlink(missing_ok=True)
            raise
        rehearsal_items = (rehearsal_result.get("daily_job") or {}).get("items") or []
        rehearsal_account_set = {str(item.get("account") or "") for item in rehearsal_items}
        calculated_account_set = set(rehearsal_result.get("calculated_accounts") or ())
        skipped_accounts = list(rehearsal_result.get("skipped_accounts") or ())
        rehearsal_ok = bool(
            rehearsal_result.get("success") is True
            and rehearsal_result.get("ok") is True
            and len(rehearsal_result.get("issues") or ()) == 0
            and len(skipped_accounts) == 0
            and len(rehearsal_items) == len(target_rehearsal_accounts)
            and rehearsal_account_set == set(target_rehearsal_accounts)
            and calculated_account_set == set(target_rehearsal_accounts)
            and all(
                item.get("success") is True and item.get("status") == "dry_run"
                for item in rehearsal_items
            )
        )

        if callable(pre_unfreeze_hook):
            pre_unfreeze_hook(resolved_data, resolved_recovery, resolved_baseline)

        # Step 7: Pure-filesystem pre-unfreeze verification BEFORE releasing LOCK_EX
        t0_verify = verify_cutover_t0_baseline(resolved_baseline)

        if not rehearsal_ok:
            resolved_baseline.unlink(missing_ok=True)
            skip_hint = (
                f" (skipped_existing_nav on {skipped_accounts}; choose a non-finalized calculable date)"
                if skipped_accounts
                else ""
            )
            raise MigrationError(
                f"isolated T0 rehearsal failed{skip_hint}; refusing to publish passing cutover baseline",
                code="T0_REHEARSAL_FAILED",
                details={
                    "rehearsal": rehearsal_result,
                    "t0_verification": t0_verify,
                },
            )

    overall_ok = bool(t0_verify["ok"]) and rehearsal_ok
    return {
        "success": overall_ok,
        "ok": overall_ok,
        "baseline_path": str(resolved_baseline),
        "recovery_dir": str(resolved_recovery),
        "manifest_sha256": backup_result["manifest_sha256"],
        "config_preflight": config_preflight,
        "lag_check": lag_check,
        "pre_sampling_check": pre_sampling_check,
        "rehearsal": rehearsal_result,
        "t0_verification": t0_verify,
    }


# ==============================================================================
# Phase 4: Three-DB Row-Level Diff Audit (pm storage diff-baseline, T1 only)
# ==============================================================================


def _diff_table_rows(
    base_conn: sqlite3.Connection,
    live_conn: sqlite3.Connection,
    *,
    table: str,
    pk_cols: tuple[str, ...],
) -> Dict[str, Any]:
    """Compute exact added/modified/deleted rows between baseline and live by primary key."""
    base_rows = base_conn.execute(f"SELECT * FROM {table}").fetchall()
    live_rows = live_conn.execute(f"SELECT * FROM {table}").fetchall()

    def _pk_tuple(row: sqlite3.Row) -> tuple[Any, ...]:
        return tuple(row[col] for col in pk_cols)

    def _pk_repr(pk: tuple[Any, ...]) -> Any:
        if len(pk) == 1:
            return pk[0]
        return {col: val for col, val in zip(pk_cols, pk)}

    base_map = {_pk_tuple(r): dict(r) for r in base_rows}
    live_map = {_pk_tuple(r): dict(r) for r in live_rows}

    added: List[Dict[str, Any]] = []
    deleted: List[Dict[str, Any]] = []
    modified: List[Dict[str, Any]] = []

    for pk in sorted(set(live_map) - set(base_map), key=lambda k: tuple(str(x) for x in k)):
        added.append({
            "pk": _pk_repr(pk),
            "row": live_map[pk],
        })

    for pk in sorted(set(base_map) - set(live_map), key=lambda k: tuple(str(x) for x in k)):
        deleted.append({
            "pk": _pk_repr(pk),
            "row": base_map[pk],
        })

    for pk in sorted(set(base_map) & set(live_map), key=lambda k: tuple(str(x) for x in k)):
        b_row = base_map[pk]
        l_row = live_map[pk]
        changes: Dict[str, Dict[str, Any]] = {}
        for col in sorted(set(b_row) | set(l_row)):
            if b_row.get(col) != l_row.get(col):
                changes[col] = {"before": b_row.get(col), "after": l_row.get(col)}
        if changes:
            modified.append({
                "pk": _pk_repr(pk),
                "changes": changes,
            })

    return {
        "primary_key": list(pk_cols),
        "baseline_count": len(base_map),
        "live_count": len(live_map),
        "added_count": len(added),
        "modified_count": len(modified),
        "deleted_count": len(deleted),
        "has_diff": bool(added or modified or deleted),
        "added": added,
        "modified": modified,
        "deleted": deleted,
    }


def _diff_summary_tables(
    base_conn: sqlite3.Connection,
    live_conn: sqlite3.Connection,
    *,
    declared_summary_tables: Sequence[str],
    row_level_table_names: set[str],
) -> tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Compute row-count & content-digest deltas for summary-level tables."""
    base_all = {
        str(r[0])
        for r in base_conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    live_all = {
        str(r[0])
        for r in live_conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    discovered_extra = sorted((base_all | live_all) - row_level_table_names - set(declared_summary_tables))
    summary_order = list(declared_summary_tables) + discovered_extra

    summaries: Dict[str, Dict[str, Any]] = {}
    for tbl in summary_order:
        in_base = tbl in base_all
        in_live = tbl in live_all
        b_rows = (
            [dict(r) for r in base_conn.execute(f"SELECT * FROM {tbl}").fetchall()]
            if in_base
            else []
        )
        l_rows = (
            [dict(r) for r in live_conn.execute(f"SELECT * FROM {tbl}").fetchall()]
            if in_live
            else []
        )
        b_digest = _sha256_canonical(sorted(_canonical_json(r) for r in b_rows))
        l_digest = _sha256_canonical(sorted(_canonical_json(r) for r in l_rows))
        summaries[tbl] = {
            "baseline_count": len(b_rows),
            "live_count": len(l_rows),
            "count_delta": len(l_rows) - len(b_rows),
            "changed": (in_base != in_live) or (b_digest != l_digest),
        }
    return summaries, summary_order


def _diff_one_db(
    *,
    base_db_path: Path,
    live_db_path: Path,
    row_specs: Sequence[tuple[str, tuple[str, ...]]],
    summary_tables: Sequence[str],
    read_write_seq: bool = False,
) -> Dict[str, Any]:
    if not base_db_path.is_file():
        raise MigrationError(f"baseline DB missing: {base_db_path}", code="MISSING_BASELINE_DB")
    if not live_db_path.is_file():
        raise MigrationError(f"live DB missing: {live_db_path}", code="MISSING_LIVE_DB")

    base_conn = _open_readonly(base_db_path)
    live_conn: Optional[sqlite3.Connection] = None
    try:
        live_conn = _open_readonly(live_db_path)
        # Pin a single consistent read transaction snapshot on both DBs before reading any table
        # so concurrent WAL commits can never produce mixed pre/post-commit rows across tables.
        base_conn.execute("BEGIN DEFERRED")
        base_conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        live_conn.execute("BEGIN DEFERRED")
        live_conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()

        row_diffs: Dict[str, Dict[str, Any]] = {}
        row_table_names: set[str] = set()
        for table, pk_cols in row_specs:
            row_table_names.add(table)
            row_diffs[table] = _diff_table_rows(
                base_conn,
                live_conn,
                table=table,
                pk_cols=pk_cols,
            )
        summary_diffs, covered_summary = _diff_summary_tables(
            base_conn,
            live_conn,
            declared_summary_tables=summary_tables,
            row_level_table_names=row_table_names,
        )
        live_write_seq: Optional[int] = None
        if read_write_seq:
            ws_row = live_conn.execute(
                "SELECT value FROM db_meta WHERE key = 'write_seq'"
            ).fetchone()
            live_write_seq = int(ws_row["value"]) if ws_row is not None else None

        has_diff = any(item["has_diff"] for item in row_diffs.values()) or any(
            item["changed"] for item in summary_diffs.values()
        )
        result: Dict[str, Any] = {
            "has_diff": has_diff,
            "row_level_tables": row_diffs,
            "summary_tables": summary_diffs,
            "coverage": {
                "row_level_diff_tables": [t for t, _ in row_specs],
                "summary_count_tables": covered_summary,
            },
        }
        if read_write_seq:
            result["live_write_seq"] = live_write_seq
        return result
    finally:
        if live_conn is not None:
            try:
                if live_conn.in_transaction:
                    live_conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            live_conn.close()
        try:
            if base_conn.in_transaction:
                base_conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        base_conn.close()


def diff_baseline(
    *,
    baseline_path: Path | str,
    data_dir: Optional[Path | str] = None,
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """Phase 4: Three-DB primary-key row-level diff against immutable cutover recovery set.

    Strictly for T1 audit/troubleshooting; NEVER used to determine T0 rollback eligibility.
    Fails closed if the recovery set manifest or any backup DB SHA-256 is tampered or missing.
    Captures one consistent 3-DB snapshot under ``host_quiesce_exclusive`` and reads all tables
    plus ``write_seq`` from pinned read transactions so concurrent commits are never torn.
    """
    validated_timeout = validate_quiesce_timeout(timeout)
    assert validated_timeout is not None
    bpath = Path(baseline_path).expanduser().resolve()
    if not bpath.is_file():
        raise MigrationError(f"cutover baseline not found: {bpath}", code="INVALID_BASELINE")
    try:
        baseline = json.loads(bpath.read_text(encoding="utf-8"))
        if not isinstance(baseline, dict):
            raise ValueError("baseline must be a JSON object")
    except (json.JSONDecodeError, ValueError) as exc:
        raise MigrationError(f"corrupt cutover baseline JSON: {exc}", code="INVALID_BASELINE") from exc

    if baseline.get("baseline_version") != CUTOVER_BASELINE_VERSION:
        raise MigrationError(
            f"unsupported baseline_version: {baseline.get('baseline_version')!r}",
            code="INVALID_BASELINE",
        )
    rec_spec = baseline.get("recovery_set")
    live_spec = baseline.get("live_target_snapshot")
    if not isinstance(rec_spec, Mapping) or not isinstance(live_spec, Mapping):
        raise MigrationError("baseline missing recovery_set or live_target_snapshot", code="INVALID_BASELINE")

    rec_dir = Path(str(rec_spec.get("dir") or "")).expanduser().resolve()
    expected_manifest_sha = str(rec_spec.get("manifest_sha256") or "").strip().lower()
    if not _is_sha256_hex(expected_manifest_sha):
        raise MigrationError("baseline recovery_set lacks valid manifest_sha256", code="INVALID_BASELINE")

    # Fail-closed verification of immutable recovery set manifest + all 3 backup DBs.
    try:
        manifest, _verification = _validate_manifest_and_files(
            rec_dir,
            expected_manifest_sha256=expected_manifest_sha,
        )
    except RecoveryVerificationError as exc:
        raise MigrationError(str(exc), code=exc.code) from exc

    live_dir = (
        Path(data_dir).expanduser().resolve()
        if data_dir is not None
        else Path(str(live_spec.get("data_dir") or "")).expanduser().resolve()
    )

    for req_db in REQUIRED_RECOVERY_DBS:
        if not (live_dir / req_db).is_file():
            raise MigrationError(f"live DB missing: {live_dir / req_db}", code="MISSING_LIVE_DB")

    # Capture ONE consistent cross-DB snapshot of all 3 live DBs under host_quiesce_exclusive.
    with tempfile.TemporaryDirectory(prefix="pm_diff_baseline_snap_") as snap_dir_str:
        snap_dir = Path(snap_dir_str)
        with host_quiesce_exclusive(data_dir=live_dir, timeout=validated_timeout):
            _sqlite_backup_file(live_dir / "portfolio.sqlite3", snap_dir / "portfolio.sqlite3")
            _sqlite_backup_file(live_dir / "cash_flow_effects.sqlite3", snap_dir / "cash_flow_effects.sqlite3")
            _sqlite_backup_file(live_dir / "pm_operation_state.sqlite3", snap_dir / "pm_operation_state.sqlite3")

        portfolio_diff = _diff_one_db(
            base_db_path=rec_dir / "portfolio.sqlite3",
            live_db_path=snap_dir / "portfolio.sqlite3",
            row_specs=PORTFOLIO_ROW_DIFF_TABLES,
            summary_tables=PORTFOLIO_SUMMARY_TABLES,
            read_write_seq=True,
        )
        effects_diff = _diff_one_db(
            base_db_path=rec_dir / "cash_flow_effects.sqlite3",
            live_db_path=snap_dir / "cash_flow_effects.sqlite3",
            row_specs=EFFECTS_ROW_DIFF_TABLES,
            summary_tables=EFFECTS_SUMMARY_TABLES,
        )
        operation_diff = _diff_one_db(
            base_db_path=rec_dir / "pm_operation_state.sqlite3",
            live_db_path=snap_dir / "pm_operation_state.sqlite3",
            row_specs=OPERATION_ROW_DIFF_TABLES,
            summary_tables=OPERATION_SUMMARY_TABLES,
        )

    live_write_seq = portfolio_diff.pop("live_write_seq", None)
    baseline_write_seq = int(manifest["portfolio_write_seq"])

    has_any_diff = bool(
        portfolio_diff["has_diff"]
        or effects_diff["has_diff"]
        or operation_diff["has_diff"]
        or (live_write_seq != baseline_write_seq)
    )

    return {
        "success": True,
        "audit_purpose": "t1_troubleshooting_only",
        "t0_rollback_eligible": False,
        "baseline_path": str(bpath),
        "recovery_dir": str(rec_dir),
        "manifest_sha256": expected_manifest_sha,
        "live_data_dir": str(live_dir),
        "baseline_write_seq": baseline_write_seq,
        "live_write_seq": live_write_seq,
        "has_any_diff": has_any_diff,
        "databases": {
            "portfolio.sqlite3": portfolio_diff,
            "cash_flow_effects.sqlite3": effects_diff,
            "pm_operation_state.sqlite3": operation_diff,
        },
        "coverage": {
            "portfolio.sqlite3": portfolio_diff["coverage"],
            "cash_flow_effects.sqlite3": effects_diff["coverage"],
            "pm_operation_state.sqlite3": operation_diff["coverage"],
        },
    }


__all__ = [
    "ACCOUNT_SLUG_RE",
    "ALL_FEISHU_TABLES",
    "CORE_FEISHU_TABLES",
    "CUTOVER_BASELINE_VERSION",
    "EFFECTS_ROW_DIFF_TABLES",
    "EFFECTS_SUMMARY_TABLES",
    "EXPORT_MANIFEST_VERSION",
    "LIVE_TARGET_TRACKED_FILES",
    "MigrationError",
    "OPERATION_ROW_DIFF_TABLES",
    "OPERATION_SUMMARY_TABLES",
    "PORTFOLIO_ROW_DIFF_TABLES",
    "PORTFOLIO_SUMMARY_TABLES",
    "RECORD_ID_RE",
    "audit_feishu_for_migration",
    "check_effects_scan_lag",
    "diff_baseline",
    "import_feishu_to_sqlite",
    "load_static_export",
    "prepare_cutover_baseline",
    "run_parity_check",
    "run_shadow_workflow_parity",
    "run_t0_isolated_rehearsal",
    "sample_live_target_snapshot",
    "verify_cutover_t0_baseline",
    "verify_l1_data_parity",
    "verify_l2_parity",
]
