"""SQLite repository for holdings and effect_apply_receipts."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import json
from math import isfinite
import sqlite3
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence
import uuid

from src.domain.broker_policy import (
    find_account_broker_conflicts,
    normalize_broker_identity,
)
from src.domain.holding_dates import format_holding_date, parse_holding_date
from src.domain.holding_mutations import (
    AmbiguousHoldingIdentityError,
    HOLDING_REQUIRED_VALUE_FIELDS,
    HoldingIdentity,
    HoldingMutationConflictError,
    HoldingMutationProofError,
    HoldingPatch,
    HoldingRepairPatch,
    HoldingTarget,
    canonical_holding,
    explicit_holding_owned_fields,
    holding_exact_state_info,
    holding_state_digest,
    holding_values,
    raw_holding_state_digest,
)
from src.domain.holdings import RawHoldingRecord
from src.domain.snapshot_contracts import exact_holding_quantity
from src.feishu.repositories.holdings_repository import HoldingsIntegrityError
from src.models import (
    AssetClass,
    AssetType,
    CASH_ASSET_ID,
    HKD_CASH_ASSET_ID,
    Holding,
    Industry,
    MONEY_QUANT,
    USD_CASH_ASSET_ID,
)
from src.time_utils import bj_now_naive, remaining_timeout

from ..connection import (
    _table_has_column,
    encode_source_timestamp,
    decode_source_timestamp,
    sync_holding_source_timestamps,
    NumericDomainError,
    SqliteConnectionManager,
    canonical_decimal_text,
    decimal_scale,
    is_cash_like_holding,
    parse_strict_decimal,
    utc_now_iso,
    validate_contract_multiplier,
    validate_holding_quantity,
    validate_price_or_cost,
)
from ..migrations import bump_write_seq
from .accounts import ensure_account_in_tx, record_audit_log_in_tx


_UNSET = object()
_VALID_DATA_SOURCES = frozenset(
    {"futu_sync", "manual", "cash_flow_effect", "feishu_import", "repair"}
)
_CASH_ASSET_CURRENCY = {
    CASH_ASSET_ID: "CNY",
    USD_CASH_ASSET_ID: "USD",
    HKD_CASH_ASSET_ID: "HKD",
}


def _validate_asset_class(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, AssetClass):
        return value.value
    cleaned = str(value).strip()
    if not cleaned:
        return None
    try:
        return AssetClass(cleaned).value
    except ValueError as exc:
        raise ValueError(f"invalid asset_class: {value!r}") from exc


def _validate_industry(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, Industry):
        return value.value
    cleaned = str(value).strip()
    if not cleaned:
        return None
    try:
        return Industry(cleaned).value
    except ValueError as exc:
        raise ValueError(f"invalid industry: {value!r}") from exc


def _is_float_lossy(raw_value: Any) -> bool:
    if raw_value in (None, ""):
        return False
    dec = parse_strict_decimal(raw_value, field_name="number")
    try:
        projected = Decimal(str(float(dec)))
    except (OverflowError, ValueError):
        return True
    return projected != dec


def _is_avg_cost_projection_lossy(raw_value: Any) -> bool:
    if raw_value in (None, ""):
        return False
    dec = parse_strict_decimal(raw_value, field_name="avg_cost")
    with localcontext() as ctx:
        ctx.prec = 80
        quantized = dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if quantized != dec:
        return True
    return _is_float_lossy(dec)


def _parse_tag_json(raw: Any) -> List[str]:
    if raw in (None, ""):
        return []
    candidate = raw
    if isinstance(candidate, str):
        try:
            candidate = json.loads(candidate)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError("invalid tag") from exc
    if not isinstance(candidate, list) or not all(isinstance(item, str) for item in candidate):
        raise ValueError("invalid tag")
    return list(candidate)


def _dump_tag_json(value: Any) -> str:
    if value is None:
        return "[]"
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ValueError("tag must be a list of strings")
    return json.dumps(list(value), ensure_ascii=False, separators=(",", ":"))


def _strict_holding_float(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"invalid {field_name}: {value}")
    try:
        parsed = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field_name}: {value}") from exc
    if not parsed.is_finite():
        raise ValueError(f"invalid {field_name}: {value}")
    try:
        result = float(parsed)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"invalid {field_name}: {value}") from exc
    if not isfinite(result):
        raise ValueError(f"invalid {field_name}: {value}")
    return result


def _row_to_raw_holding_record(row: sqlite3.Row, *, fetched_at: datetime) -> RawHoldingRecord:
    raw_fields: dict[str, Any] = {
        "asset_id": row["asset_id"],
        "asset_name": row["asset_name"],
        "asset_type": row["asset_type"],
        "account": row["account"],
        "broker": row["broker"],
        "quantity": row["quantity"],
        "avg_cost": row["avg_cost"],
        "contract_multiplier": row["contract_multiplier"],
        "currency": row["currency"],
        "asset_class": row["asset_class"],
        "industry": row["industry"],
        "tag": _parse_tag_json(row["tag_json"]),
        "created_at": decode_source_timestamp(row, raw_col="legacy_created_at_raw_json", text_col="legacy_created_at"),
        "updated_at": decode_source_timestamp(row, raw_col="legacy_updated_at_raw_json", text_col="legacy_updated_at"),
    }
    return RawHoldingRecord(
        record_id=str(row["record_id"]),
        raw_fields=raw_fields,
        source="sqlite",
        fetched_at=fetched_at,
        row_version=int(row["row_version"]),
    )


def _project_raw_contract_multiplier(raw: Any) -> Any:
    """Normalize exact integral multipliers to int without truncating non-integer legacy values."""
    if raw is None or isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw
    try:
        parsed = parse_strict_decimal(raw, field_name="contract_multiplier")
    except NumericDomainError:
        return raw
    if decimal_scale(parsed) == 0:
        return int(parsed)
    return raw


def _row_to_decimal_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "record_id": str(row["record_id"]),
        "account": str(row["account"]),
        "broker": str(row["broker"]),
        "asset_id": str(row["asset_id"]),
        "asset_name": str(row["asset_name"]),
        "asset_type": str(row["asset_type"]),
        "quantity": parse_strict_decimal(row["quantity"], field_name="quantity"),
        "quantity_text": str(row["quantity"]),
        "avg_cost": (
            parse_strict_decimal(row["avg_cost"], field_name="avg_cost")
            if row["avg_cost"] not in (None, "")
            else None
        ),
        "avg_cost_text": row["avg_cost"],
        "contract_multiplier": _project_raw_contract_multiplier(row["contract_multiplier"]),
        "currency": str(row["currency"]),
        "asset_class": row["asset_class"],
        "industry": row["industry"],
        "tag": _parse_tag_json(row["tag_json"]),
        "data_source": str(row["data_source"]),
        "online_sync_at_utc": row["online_sync_at_utc"],
        "manual_snapshot_at_utc": row["manual_snapshot_at_utc"],
        "snapshot_as_of": row["snapshot_as_of"],
        "source_snapshot_id": row["source_snapshot_id"],
        "row_version": int(row["row_version"]),
        "legacy_created_at": row["legacy_created_at"],
        "legacy_updated_at": row["legacy_updated_at"],
        "created_at_utc": str(row["created_at_utc"]),
        "updated_at_utc": str(row["updated_at_utc"]),
        "imported_at_utc": row["imported_at_utc"],
    }


def _dict_to_holding(data: Mapping[str, Any], *, row_version: Optional[int] = None) -> Holding:
    required_text = ("asset_id", "asset_name", "asset_type", "account", "broker", "currency")
    missing = [
        field
        for field in required_text
        if data.get(field) is None or not str(data.get(field)).strip()
    ]
    if data.get("quantity") is None or (
        isinstance(data.get("quantity"), str) and not data.get("quantity").strip()
    ):
        missing.append("quantity")
    if missing:
        raise ValueError("missing required holdings fields: " + ", ".join(sorted(missing)))

    try:
        asset_type = AssetType(str(data["asset_type"]).strip().lower())
    except ValueError as exc:
        raise ValueError(f"invalid asset_type: {data.get('asset_type')}") from exc
    _strict_holding_float(data["quantity"], field_name="quantity")
    exact_quantity = parse_strict_decimal(data["quantity"], field_name="quantity")
    currency = str(data["currency"]).strip().upper()
    if not currency.isascii() or not currency.isalpha() or not 3 <= len(currency) <= 5:
        raise ValueError(f"invalid currency: {data.get('currency')}")
    if data.get("avg_cost") not in (None, ""):
        _strict_holding_float(data.get("avg_cost"), field_name="avg_cost")
        exact_avg_cost = parse_strict_decimal(data.get("avg_cost"), field_name="avg_cost")
    else:
        exact_avg_cost = None
    tag = _parse_tag_json(data.get("tag"))
    created_at = parse_holding_date(data.get("created_at"), field_name="created_at")
    updated_at = parse_holding_date(data.get("updated_at"), field_name="updated_at")
    holding = Holding(
        record_id=data.get("record_id"),
        asset_id=str(data["asset_id"]).strip(),
        asset_name=str(data["asset_name"]).strip(),
        asset_type=asset_type,
        broker=str(data["broker"]).strip(),
        account=str(data["account"]).strip(),
        quantity=exact_quantity,
        avg_cost=exact_avg_cost,
        contract_multiplier=data.get("contract_multiplier") or None,
        currency=currency,
        asset_class=AssetClass(data.get("asset_class")) if data.get("asset_class") else None,
        industry=Industry(data.get("industry")) if data.get("industry") else None,
        tag=tag,
        created_at=created_at,
        updated_at=updated_at,
    )
    holding._quantity_from_float = False
    holding._avg_cost_from_float = False
    if row_version is not None:
        holding._exact_decimal_state = {
            "quantity": canonical_decimal_text(exact_quantity, field_name="quantity"),
            "avg_cost": (
                canonical_decimal_text(exact_avg_cost, field_name="avg_cost")
                if exact_avg_cost is not None
                else None
            ),
            "row_version": int(row_version),
        }
    return holding


def _convert_raw_holdings(records: Sequence[RawHoldingRecord]) -> List[Holding]:
    converted: List[Holding] = []
    errors: List[Dict[str, str]] = []
    identities: Dict[tuple[str, str, str], List[str]] = {}
    for record in records:
        raw_identity = tuple(
            str(record.raw_fields.get(field) or "").strip()
            for field in ("asset_id", "account", "broker")
        )
        if all(raw_identity):
            identities.setdefault(raw_identity, []).append(record.record_id)
        fields = dict(record.raw_fields)
        fields["record_id"] = record.record_id
        try:
            converted.append(_dict_to_holding(fields, row_version=record.row_version))
        except (TypeError, ValueError) as exc:
            errors.append({"record_id": record.record_id, "error": str(exc)})
    for identity, record_ids in identities.items():
        if len(record_ids) < 2:
            continue
        message = (
            "duplicate holding identity: "
            f"asset_id={identity[0]}, account={identity[1]}, broker={identity[2]}"
        )
        for duplicate_record_id in record_ids:
            errors.append({"record_id": duplicate_record_id, "error": message})
    if errors:
        raise HoldingsIntegrityError(errors)
    return converted


def _find_holding_identity(
    holdings: Iterable[Holding],
    identity: HoldingIdentity,
) -> Optional[Holding]:
    matches = [item for item in holdings if HoldingIdentity.from_holding(item) == identity]
    if len(matches) > 1:
        raise RuntimeError(f"duplicate holding identity: {identity}")
    return matches[0] if matches else None


def _validate_target_numeric_domains(
    *,
    asset_id: str,
    asset_type: Any,
    quantity: Any,
    avg_cost: Any,
    contract_multiplier: Any,
) -> tuple[str, Optional[str], Optional[int]]:
    cash_like = is_cash_like_holding(asset_id, asset_type)
    qty_dec = validate_holding_quantity(quantity, is_cash_like=cash_like, field_name="quantity")
    avg_cost_text = (
        canonical_decimal_text(
            validate_price_or_cost(avg_cost, field_name="avg_cost"),
            field_name="avg_cost",
        )
        if avg_cost is not None
        else None
    )
    multiplier_int = (
        validate_contract_multiplier(contract_multiplier, field_name="contract_multiplier")
        if contract_multiplier is not None
        else None
    )
    return canonical_decimal_text(qty_dec, field_name="quantity"), avg_cost_text, multiplier_int


class SqliteHoldingsRepository:
    """SQLite holdings repository with full protocol parity + Decimal-native writes."""

    def __init__(self, conn_manager: SqliteConnectionManager) -> None:
        self._conn_manager = conn_manager

    @contextmanager
    def _batch_transaction(self):
        failure = None
        try:
            with self._conn_manager.write_transaction() as conn:
                try:
                    yield conn
                except Exception as exc:
                    failure = exc
                    raise
        except Exception as exc:
            # The transaction manager re-raises the original exception only
            # after successful rollback. Commit/rollback failures stay unknown.
            if exc is failure:
                exc.holdings_batch_rolled_back = True
            raise

    def _prove_bulk_targets(self, conn, expected):
        for target, overrides, record_id in expected:
            row = conn.execute("SELECT * FROM holdings WHERE record_id = ?", (record_id,)).fetchone()
            if row is None:
                raise HoldingMutationProofError("SQLite holding batch final record is missing")
            actual = _convert_raw_holdings([
                _row_to_raw_holding_record(row, fetched_at=datetime.now(UTC))
            ])[0]
            if actual.record_id != record_id or HoldingIdentity.from_holding(actual) != target.identity:
                raise HoldingMutationProofError("SQLite holding batch final identity disagrees")
            values = holding_values(actual)
            differences = []
            for field_name in sorted(target.owned_fields | {"quantity", "avg_cost", "contract_multiplier"}):
                if field_name == "quantity":
                    matches = actual.exact_quantity == overrides.get(field_name, target.exact_quantity)
                elif field_name == "avg_cost":
                    matches = actual.exact_avg_cost == overrides.get(field_name, target.exact_avg_cost)
                else:
                    matches = values[field_name] == target.values[field_name]
                if not matches:
                    differences.append(field_name)
            if differences:
                raise HoldingMutationProofError(
                    f"SQLite holding batch final readback disagrees: mismatched={differences}"
                )

    # ========== Read helpers ==========

    def _raw_holdings_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        account: Optional[str] = None,
        record_id: Optional[str] = None,
        fetched_at: Optional[datetime] = None,
    ) -> List[RawHoldingRecord]:
        ts = fetched_at or datetime.now(UTC)
        if record_id is not None:
            rows = conn.execute(
                "SELECT * FROM holdings WHERE record_id = ?",
                (record_id,),
            ).fetchall()
        elif account is not None:
            rows = conn.execute(
                "SELECT * FROM holdings WHERE account = ? ORDER BY broker ASC, asset_id ASC",
                (account,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM holdings ORDER BY account ASC, broker ASC, asset_id ASC"
            ).fetchall()
        return [_row_to_raw_holding_record(row, fetched_at=ts) for row in rows]

    def get_raw_holdings(
        self,
        *,
        account: Optional[str] = None,
        record_id: Optional[str] = None,
        deadline: float | None = None,
        require_complete: bool = False,
    ) -> List[RawHoldingRecord]:
        requested_account = str(account).strip() if account is not None else None
        requested_record_id = str(record_id).strip() if record_id is not None else None
        if account is not None and not requested_account:
            raise ValueError("account must not be blank")
        if record_id is not None and not requested_record_id:
            raise ValueError("record_id must not be blank")
        if requested_account is not None and requested_record_id is not None:
            raise ValueError("account and record_id are mutually exclusive")
        fetched_at = datetime.now(UTC)
        remaining_timeout(deadline, float("inf"))
        with self._conn_manager.read_connection(deadline=deadline) as conn:
            records = self._raw_holdings_in_conn(
                conn,
                account=requested_account,
                record_id=requested_record_id,
                fetched_at=fetched_at,
            )
        remaining_timeout(deadline, float("inf"))
        return records

    def convert_raw_holdings(self, records: Sequence[RawHoldingRecord]) -> List[Holding]:
        return _convert_raw_holdings(records)

    def get_holdings(
        self,
        account: Optional[str] = None,
        asset_type: Optional[str] = None,
        include_empty: bool = False,
        *,
        deadline: float | None = None,
    ) -> List[Holding]:
        requested_account = str(account).strip() if account is not None else None
        if account is not None and not requested_account:
            raise ValueError("account must not be blank")
        converted = self.convert_raw_holdings(
            self.get_raw_holdings(account=requested_account, deadline=deadline)
        )
        holdings: List[Holding] = []
        for holding in converted:
            if asset_type and holding.asset_type.value != str(asset_type).strip().lower():
                continue
            exact_qty = parse_strict_decimal(exact_holding_quantity(holding), field_name="quantity")
            if not include_empty and exact_qty == 0:
                continue
            if (
                not include_empty
                and exact_qty < 0
                and holding.asset_type not in {AssetType.CASH, AssetType.OPTION}
            ):
                continue
            holdings.append(holding)
        holdings.sort(key=lambda item: (item.asset_type.value if item.asset_type else "", item.asset_id))
        return holdings

    def get_holdings_fresh(
        self,
        *,
        account: Optional[str] = None,
        asset_type: Optional[str] = None,
        include_empty: bool = True,
    ) -> List[Holding]:
        converted = self.convert_raw_holdings(self.get_raw_holdings(account=account))
        holdings: List[Holding] = []
        for holding in converted:
            if asset_type and holding.asset_type.value != str(asset_type).strip().lower():
                continue
            exact_qty = parse_strict_decimal(exact_holding_quantity(holding), field_name="quantity")
            if not include_empty and exact_qty == 0:
                continue
            if (
                not include_empty
                and exact_qty < 0
                and holding.asset_type not in {AssetType.CASH, AssetType.OPTION}
            ):
                continue
            holdings.append(holding)
        holdings.sort(key=lambda item: (item.account, item.broker, item.asset_id))
        return holdings

    def get_holding(
        self,
        asset_id: str,
        account: str,
        broker: Optional[str] = None,
    ) -> Optional[Holding]:
        requested_asset_id = str(asset_id or "").strip()
        requested_account = str(account or "").strip()
        if not requested_asset_id or not requested_account:
            raise ValueError("asset_id and account are required")
        requested_broker = str(broker or "").strip() if broker is not None else None
        if broker is not None and not requested_broker:
            raise ValueError("broker must not be blank")
        converted = self.convert_raw_holdings(self.get_raw_holdings(account=requested_account))
        if requested_broker is not None:
            return _find_holding_identity(
                converted,
                HoldingIdentity(requested_asset_id, requested_account, requested_broker),
            )
        candidates = [
            item
            for item in converted
            if item.asset_id == requested_asset_id and item.account == requested_account
        ]
        if len(candidates) > 1:
            brokers = sorted({item.broker for item in candidates})
            raise AmbiguousHoldingIdentityError(
                "holding lookup requires broker; "
                f"asset_id={requested_asset_id}, account={requested_account}, brokers={brokers}"
            )
        return candidates[0] if candidates else None

    def get_holding_fresh(self, asset_id: str, account: str, broker: str) -> Optional[Holding]:
        identity = HoldingIdentity(asset_id, account, broker)
        converted = self.convert_raw_holdings(self.get_raw_holdings(account=identity.account))
        found = _find_holding_identity(converted, identity)
        return canonical_holding(found) if found is not None else None

    def get_cash_holdings_fresh(self, account: Optional[str] = None) -> List[Holding]:
        cash_currencies = {
            CASH_ASSET_ID: "CNY",
            USD_CASH_ASSET_ID: "USD",
            HKD_CASH_ASSET_ID: "HKD",
        }
        selected: List[RawHoldingRecord] = []
        errors: List[Dict[str, str]] = []
        for record in self.get_raw_holdings(account=account):
            fields = record.raw_fields
            try:
                asset_type = AssetType(str(fields.get("asset_type") or "").strip().lower())
                asset_id = fields.get("asset_id")
                if not isinstance(asset_id, str) or not asset_id.strip():
                    raise ValueError("missing or invalid asset_id")
                asset_id = asset_id.strip()
                if asset_type != AssetType.CASH:
                    if asset_id.upper() in cash_currencies:
                        raise ValueError("reserved cash asset_id requires cash asset_type")
                    continue
                if asset_id not in cash_currencies:
                    raise ValueError("unsupported cash asset_id")
                if str(fields.get("currency") or "").strip().upper() != cash_currencies[asset_id]:
                    raise ValueError("cash asset_id and currency mismatch")
                selected.append(record)
            except ValueError as exc:
                errors.append({"record_id": record.record_id, "error": str(exc)})
        try:
            holdings = _convert_raw_holdings(selected)
        except HoldingsIntegrityError as exc:
            errors.extend(exc.errors)
            holdings = []
        if errors:
            raise HoldingsIntegrityError(errors)
        holdings.sort(key=lambda item: (item.account, item.broker, item.asset_id))
        return holdings

    # ========== Protocol write methods ==========

    def _verify_sqlite_base_binding(
        self,
        *,
        live_row: sqlite3.Row,
        current: Holding,
        identity: HoldingIdentity,
        base_record_id: str,
        base_digest: str,
        base_row_version: Optional[int],
        base_exact_digest: Optional[str],
        label: str = "holding",
    ) -> None:
        if current.record_id != base_record_id:
            raise HoldingMutationConflictError(
                f"{label} base record changed: expected={base_record_id}, actual={current.record_id}"
            )
        if holding_state_digest(current) != base_digest:
            raise HoldingMutationConflictError(
                f"{label} fresh base digest changed: {identity}"
            )
        if base_row_version is not None or base_exact_digest is not None:
            live_ver, live_exact = holding_exact_state_info(current)
            if (
                live_ver != base_row_version
                or (base_exact_digest is not None and live_exact != base_exact_digest)
            ):
                raise HoldingMutationConflictError(
                    f"{label} exact Decimal/version baseline changed: {identity} "
                    f"(expected v{base_row_version}, actual v{live_ver})"
                )
        elif _is_float_lossy(live_row["quantity"]) or _is_avg_cost_projection_lossy(live_row["avg_cost"]):
            raise HoldingMutationConflictError(
                f"{label} has high-precision Decimal state that cannot be verified by a "
                f"float-only digest: {identity}"
            )

    def _load_identity_row_in_tx(
        self,
        conn: sqlite3.Connection,
        identity: HoldingIdentity,
    ) -> tuple[Optional[sqlite3.Row], Optional[Holding]]:
        live_row = conn.execute(
            "SELECT * FROM holdings WHERE account = ? AND broker = ? AND asset_id = ?",
            (identity.account, identity.broker, identity.asset_id),
        ).fetchone()
        if live_row is None:
            return None, None
        holding = _convert_raw_holdings(
            [_row_to_raw_holding_record(live_row, fetched_at=datetime.now(UTC))]
        )[0]
        return live_row, holding

    def _apply_holding_target_in_tx(
        self,
        conn: sqlite3.Connection,
        target: HoldingTarget,
        *,
        data_source: str = "manual",
        now_utc: str,
        now_legacy: str,
        preloaded_by_identity: Optional[Dict[HoldingIdentity, tuple[sqlite3.Row, Holding]]] = None,
        exact_overrides: Optional[Mapping[str, Any]] = None,
        proof_bindings: Optional[list] = None,
    ) -> Holding:
        if preloaded_by_identity is not None:
            loaded = preloaded_by_identity.get(target.identity)
            live_row, current = loaded if loaded is not None else (None, None)
        else:
            live_row, current = self._load_identity_row_in_tx(conn, target.identity)

        if target.base_record_id is None:
            if current is not None:
                raise HoldingMutationConflictError(
                    f"holding create base is no longer empty: {target.identity}"
                )
        else:
            if current is None or live_row is None:
                raise HoldingMutationConflictError(f"holding base disappeared: {target.identity}")
            self._verify_sqlite_base_binding(
                live_row=live_row,
                current=current,
                identity=target.identity,
                base_record_id=target.base_record_id,
                base_digest=target.base_digest,
                base_row_version=target.base_row_version,
                base_exact_digest=target.base_exact_digest,
                label="holding",
            )

        overrides = dict(exact_overrides or {})
        if current is not None and live_row is not None:
            merged_asset_type = (
                target.values["asset_type"]
                if "asset_type" in target.owned_fields
                else current.asset_type.value
            )
            AssetType(str(merged_asset_type).strip().lower())
            live_qty_dec = parse_strict_decimal(live_row["quantity"], field_name="quantity")
            live_avg_dec = (
                parse_strict_decimal(live_row["avg_cost"], field_name="avg_cost")
                if live_row["avg_cost"] not in (None, "")
                else None
            )
            if (
                "quantity" in target.owned_fields
                and "quantity" not in overrides
                and "quantity" in target.lossy_float_fields
                and _is_float_lossy(live_qty_dec)
                and float(live_qty_dec) == target.values["quantity"]
                and live_qty_dec != target.exact_quantity
            ):
                raise HoldingMutationConflictError(
                    f"refusing lossy float overwrite of high-precision quantity for {target.identity}; "
                    "pass exact Decimal/text or preserve SQLite exact state"
                )
            if (
                "avg_cost" in target.owned_fields
                and "avg_cost" not in overrides
                and "avg_cost" in target.lossy_float_fields
                and live_avg_dec is not None
                and _is_avg_cost_projection_lossy(live_avg_dec)
            ):
                with localcontext() as ctx:
                    ctx.prec = 80
                    compat_avg = float(live_avg_dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))
                if compat_avg == target.values["avg_cost"] and live_avg_dec != target.exact_avg_cost:
                    raise HoldingMutationConflictError(
                        f"refusing lossy float overwrite of high-precision avg_cost for {target.identity}; "
                        "pass exact Decimal/text or preserve SQLite exact state"
                    )
            merged_qty = (
                overrides.get("quantity", target.exact_quantity)
                if "quantity" in target.owned_fields
                else live_qty_dec
            )
            merged_avg = (
                overrides.get("avg_cost", target.exact_avg_cost)
                if "avg_cost" in target.owned_fields
                else live_avg_dec
            )
            merged_mult = (
                target.values["contract_multiplier"]
                if "contract_multiplier" in target.owned_fields
                else current.contract_multiplier
            )
            qty_text, avg_text, mult_int = _validate_target_numeric_domains(
                asset_id=target.identity.asset_id,
                asset_type=merged_asset_type,
                quantity=merged_qty,
                avg_cost=merged_avg,
                contract_multiplier=merged_mult,
            )
            updates: dict[str, Any] = {}
            for field_name in target.owned_fields:
                value = target.values[field_name]
                if field_name == "quantity":
                    updates["quantity"] = qty_text
                elif field_name == "avg_cost":
                    updates["avg_cost"] = avg_text
                elif field_name == "contract_multiplier":
                    updates["contract_multiplier"] = mult_int
                elif field_name == "asset_class":
                    updates["asset_class"] = _validate_asset_class(value)
                elif field_name == "industry":
                    updates["industry"] = _validate_industry(value)
                elif field_name == "tag":
                    updates["tag_json"] = _dump_tag_json(value)
                else:
                    updates[field_name] = value
            updates["legacy_updated_at"] = now_legacy
            if _table_has_column(conn, "holdings", "legacy_updated_at_raw_json"):
                updates["legacy_updated_at_raw_json"] = encode_source_timestamp(now_legacy)[1]
            updates["updated_at_utc"] = now_utc
            set_clauses = [f"{col} = ?" for col in updates]
            set_clauses.append("row_version = row_version + 1")
            expected_ver = int(live_row["row_version"])
            cursor = conn.execute(
                f"UPDATE holdings SET {', '.join(set_clauses)} WHERE record_id = ? AND row_version = ?",
                [*updates.values(), target.base_record_id, expected_ver],
            )
            if cursor.rowcount != 1:
                raise HoldingMutationConflictError(
                    f"holding concurrent update conflict for {target.base_record_id}"
                )
            record_id = str(target.base_record_id)
        else:
            ensure_account_in_tx(conn, target.identity.account, now_utc=now_utc)
            AssetType(str(target.values["asset_type"]).strip().lower())
            resolved_class = _validate_asset_class(target.values.get("asset_class"))
            resolved_industry = _validate_industry(target.values.get("industry"))
            qty_text, avg_text, mult_int = _validate_target_numeric_domains(
                asset_id=target.identity.asset_id,
                asset_type=target.values["asset_type"],
                quantity=overrides.get("quantity", target.exact_quantity),
                avg_cost=overrides.get("avg_cost", target.exact_avg_cost),
                contract_multiplier=target.values.get("contract_multiplier"),
            )
            record_id = f"hld_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO holdings(
                    record_id, account, broker, asset_id, asset_name, asset_type,
                    quantity, avg_cost, contract_multiplier, currency,
                    asset_class, industry, tag_json, data_source,
                    row_version, legacy_created_at, legacy_updated_at,
                    created_at_utc, updated_at_utc, imported_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, NULL)
                """,
                (
                    record_id,
                    target.identity.account,
                    target.identity.broker,
                    target.identity.asset_id,
                    target.values["asset_name"],
                    target.values["asset_type"],
                    qty_text,
                    avg_text,
                    mult_int,
                    target.values["currency"],
                    resolved_class,
                    resolved_industry,
                    _dump_tag_json(target.values.get("tag", ())),
                    data_source,
                    now_legacy,
                    now_legacy,
                    now_utc,
                    now_utc,
                ),
            )
            sync_holding_source_timestamps(conn, record_id, now_legacy, created=True)
        if proof_bindings is not None:
            proof_bindings.append((target, overrides, record_id))
        row = conn.execute("SELECT * FROM holdings WHERE record_id = ?", (record_id,)).fetchone()
        if row is None:
            raise HoldingMutationProofError('SQLite holding write record is missing before final proof')
        converted = _convert_raw_holdings(
            [_row_to_raw_holding_record(row, fetched_at=datetime.now(UTC))]
        )[0]
        if preloaded_by_identity is not None:
            preloaded_by_identity[target.identity] = (row, converted)
        return canonical_holding(converted)

    def _legacy_replace_target_in_conn(
        self,
        conn: sqlite3.Connection,
        holding: Holding,
    ) -> HoldingTarget:
        canonical = canonical_holding(holding)
        identity = HoldingIdentity.from_holding(canonical)
        _live_row, base = self._load_identity_row_in_tx(conn, identity)
        explicit = explicit_holding_owned_fields(holding)
        owned = set(explicit & {"asset_name", "asset_type", "quantity", "currency"})
        for optional_field in ("avg_cost", "asset_class", "industry", "contract_multiplier"):
            if optional_field in explicit:
                owned.add(optional_field)
        if "tag" in explicit:
            owned.add("tag")
        if base is None:
            owned.update(HOLDING_REQUIRED_VALUE_FIELDS)
            for optional_field in ("avg_cost", "asset_class", "industry", "contract_multiplier"):
                if getattr(canonical, optional_field) is not None:
                    owned.add(optional_field)
            if canonical.tag:
                owned.add("tag")
            desired = canonical
        else:
            desired = canonical_holding(base)
            incoming_values = holding_values(canonical)
            for field_name in owned:
                if field_name == "quantity":
                    desired.quantity = canonical.exact_quantity
                    desired._quantity_from_float = bool(
                        getattr(canonical, "_quantity_from_float", False)
                    )
                elif field_name == "avg_cost":
                    desired.avg_cost = canonical.exact_avg_cost
                    desired._avg_cost_from_float = bool(
                        getattr(canonical, "_avg_cost_from_float", False)
                    )
                else:
                    setattr(
                        desired,
                        field_name,
                        list(incoming_values[field_name])
                        if field_name == "tag"
                        else incoming_values[field_name],
                    )
        return HoldingTarget.from_holdings(base=base, target=desired, owned_fields=owned)

    def replace_holding(self, target: HoldingTarget | Holding) -> Holding:
        if not isinstance(target, (HoldingTarget, Holding)):
            raise TypeError("replace_holding requires HoldingTarget or Holding")
        with self._conn_manager.write_transaction() as conn:
            mutation = (
                target
                if isinstance(target, HoldingTarget)
                else self._legacy_replace_target_in_conn(conn, target)
            )
            now_utc = utc_now_iso()
            now_legacy = format_holding_date(bj_now_naive())
            result = self._apply_holding_target_in_tx(
                conn,
                mutation,
                now_utc=now_utc,
                now_legacy=now_legacy,
            )
            bump_write_seq(conn)
            return result

    def apply_holding_patch(self, patch: HoldingPatch) -> Holding:
        if not isinstance(patch, HoldingPatch):
            raise TypeError("apply_holding_patch requires HoldingPatch")
        with self._conn_manager.write_transaction() as conn:
            live_row, current = self._load_identity_row_in_tx(conn, patch.identity)
            if current is None or live_row is None or current.record_id != patch.base_record_id:
                raise HoldingMutationConflictError(
                    f"holding patch base is missing or changed: {patch.identity}"
                )
            self._verify_sqlite_base_binding(
                live_row=live_row,
                current=current,
                identity=patch.identity,
                base_record_id=patch.base_record_id,
                base_digest=patch.base_digest,
                base_row_version=patch.base_row_version,
                base_exact_digest=patch.base_exact_digest,
                label="holding patch",
            )
            desired = canonical_holding(current)
            for field_name, value in patch.values.items():
                if field_name == "quantity":
                    desired.quantity = patch.exact_quantity
                    desired._quantity_from_float = "quantity" in patch.lossy_float_fields
                elif field_name == "avg_cost":
                    desired.avg_cost = patch.exact_avg_cost
                    desired._avg_cost_from_float = "avg_cost" in patch.lossy_float_fields
                else:
                    setattr(
                        desired,
                        field_name,
                        list(value) if field_name == "tag" else value,
                    )
            target = HoldingTarget.from_holdings(
                base=current,
                target=desired,
                owned_fields=patch.owned_fields,
            )
            now_utc = utc_now_iso()
            now_legacy = format_holding_date(bj_now_naive())
            result = self._apply_holding_target_in_tx(
                conn,
                target,
                now_utc=now_utc,
                now_legacy=now_legacy,
                preloaded_by_identity={patch.identity: (live_row, current)},
            )
            bump_write_seq(conn)
            return result

    def upsert_holding(self, holding: Holding) -> Holding:
        canonical = canonical_holding(holding)
        identity = HoldingIdentity.from_holding(canonical)
        with self._conn_manager.write_transaction() as conn:
            live_row, base = self._load_identity_row_in_tx(conn, identity)
            now_utc = utc_now_iso()
            now_legacy = format_holding_date(bj_now_naive())
            exact_overrides: dict[str, Any] = {}
            preloaded: dict[HoldingIdentity, tuple[sqlite3.Row, Holding]] = {}
            if base is None or live_row is None:
                owned = set(HOLDING_REQUIRED_VALUE_FIELDS)
                for optional_field in ("avg_cost", "asset_class", "industry", "contract_multiplier"):
                    if getattr(canonical, optional_field) is not None:
                        owned.add(optional_field)
                if canonical.tag:
                    owned.add("tag")
                target = HoldingTarget.from_holdings(
                    base=None,
                    target=canonical,
                    owned_fields=owned,
                )
            else:
                preloaded[identity] = (live_row, base)
                cash_like = is_cash_like_holding(base.asset_id, base.asset_type)
                base_dec = validate_holding_quantity(
                    live_row["quantity"],
                    is_cash_like=cash_like,
                    field_name="quantity",
                )
                delta_dec = validate_holding_quantity(
                    canonical.exact_quantity,
                    is_cash_like=cash_like,
                    field_name="quantity",
                )
                with localcontext() as ctx:
                    ctx.prec = 80
                    sum_dec = base_dec + delta_dec
                validate_holding_quantity(
                    sum_dec,
                    is_cash_like=cash_like,
                    field_name="quantity",
                )
                exact_overrides["quantity"] = sum_dec
                desired = canonical_holding(base)
                desired.quantity = sum_dec
                desired._quantity_from_float = False
                owned = {"quantity"}
                if canonical.asset_name and canonical.asset_name != base.asset_name:
                    desired.asset_name = canonical.asset_name
                    owned.add("asset_name")
                target = HoldingTarget.from_holdings(
                    base=base,
                    target=desired,
                    owned_fields=owned,
                )
            result = self._apply_holding_target_in_tx(
                conn,
                target,
                now_utc=now_utc,
                now_legacy=now_legacy,
                preloaded_by_identity=preloaded,
                exact_overrides=exact_overrides,
            )
            bump_write_seq(conn)
            return result

    def upsert_holdings_bulk(
        self,
        holdings: List[Holding],
        mode: str = "additive",
    ) -> Dict[str, Any]:
        if mode not in ("additive", "replace"):
            raise ValueError(f"unsupported mode={mode}, expected 'additive' or 'replace'")
        if not holdings:
            return {"mode": mode, "updated": 0, "created": 0, "preloaded_accounts": []}

        incoming_rows = [(item, canonical_holding(item)) for item in holdings]
        accounts = sorted({item.account for _, item in incoming_rows})
        with self._batch_transaction() as conn:
            preloaded_by_identity: Dict[HoldingIdentity, tuple[sqlite3.Row, Holding]] = {}
            original_by_identity: Dict[HoldingIdentity, Holding] = {}
            working_by_identity: Dict[HoldingIdentity, Holding] = {}
            working_qty_dec: Dict[HoldingIdentity, Decimal] = {}
            working_avg_dec: Dict[HoldingIdentity, Optional[Decimal]] = {}
            owned_by_identity: Dict[HoldingIdentity, set[str]] = {}
            fetched_at = datetime.now(UTC)

            for account in accounts:
                raw_records = self._raw_holdings_in_conn(
                    conn,
                    account=account,
                    fetched_at=fetched_at,
                )
                converted_rows = _convert_raw_holdings(raw_records)
                raw_by_record_id = {str(r.record_id): r for r in raw_records}
                for row in converted_rows:
                    identity = HoldingIdentity.from_holding(row)
                    raw_rec = raw_by_record_id[str(row.record_id)]
                    live_state: dict[str, Any] = {
                        "quantity": raw_rec.raw_fields["quantity"],
                        "avg_cost": raw_rec.raw_fields.get("avg_cost"),
                        "row_version": raw_rec.row_version,
                    }
                    preloaded_by_identity[identity] = (live_state, row)
                    original_by_identity[identity] = canonical_holding(row)
                    working_by_identity[identity] = canonical_holding(row)
                    working_qty_dec[identity] = parse_strict_decimal(
                        live_state["quantity"], field_name="quantity"
                    )
                    working_avg_dec[identity] = (
                        parse_strict_decimal(live_state["avg_cost"], field_name="avg_cost")
                        if live_state["avg_cost"] not in (None, "")
                        else None
                    )

            for original_input, incoming in incoming_rows:
                identity = HoldingIdentity.from_holding(incoming)
                working = working_by_identity.get(identity)
                if working is None:
                    cash_like = is_cash_like_holding(incoming.asset_id, incoming.asset_type)
                    working_by_identity[identity] = canonical_holding(incoming)
                    working_qty_dec[identity] = validate_holding_quantity(
                        incoming.exact_quantity,
                        is_cash_like=cash_like,
                        field_name="quantity",
                    )
                    working_avg_dec[identity] = (
                        parse_strict_decimal(incoming.exact_avg_cost, field_name="avg_cost")
                        if incoming.exact_avg_cost is not None
                        else None
                    )
                    owned = set(HOLDING_REQUIRED_VALUE_FIELDS)
                    for optional_field in (
                        "avg_cost",
                        "asset_class",
                        "industry",
                        "contract_multiplier",
                    ):
                        if getattr(incoming, optional_field) is not None:
                            owned.add(optional_field)
                    if incoming.tag:
                        owned.add("tag")
                    owned_by_identity[identity] = owned
                    continue

                explicit = explicit_holding_owned_fields(original_input)
                owned = owned_by_identity.setdefault(identity, set())
                if mode == "replace":
                    if "quantity" in explicit:
                        cash_like = is_cash_like_holding(working.asset_id, working.asset_type)
                        new_qty = validate_holding_quantity(
                            incoming.exact_quantity,
                            is_cash_like=cash_like,
                            field_name="quantity",
                        )
                        if (
                            getattr(incoming, "_quantity_from_float", False)
                            and _is_float_lossy(working_qty_dec[identity])
                            and float(working_qty_dec[identity]) == incoming.quantity
                            and working_qty_dec[identity] != new_qty
                        ):
                            raise HoldingMutationConflictError(
                                f"refusing lossy float overwrite of high-precision quantity for {identity}; "
                                "pass exact Decimal/text or preserve SQLite exact state"
                            )
                        working_qty_dec[identity] = new_qty
                        working.quantity = new_qty
                        working._quantity_from_float = False
                        owned.add("quantity")
                    if "avg_cost" in explicit:
                        new_avg = (
                            parse_strict_decimal(incoming.exact_avg_cost, field_name="avg_cost")
                            if incoming.exact_avg_cost is not None
                            else None
                        )
                        existing_avg = working_avg_dec[identity]
                        if (
                            getattr(incoming, "_avg_cost_from_float", False)
                            and existing_avg is not None
                            and _is_avg_cost_projection_lossy(existing_avg)
                        ):
                            with localcontext() as ctx:
                                ctx.prec = 80
                                compat_avg = float(
                                    existing_avg.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                                )
                            if compat_avg == incoming.avg_cost and existing_avg != new_avg:
                                raise HoldingMutationConflictError(
                                    f"refusing lossy float overwrite of high-precision avg_cost for {identity}; "
                                    "pass exact Decimal/text or preserve SQLite exact state"
                                )
                        working_avg_dec[identity] = new_avg
                        working.avg_cost = new_avg
                        working._avg_cost_from_float = False
                        owned.add("avg_cost")
                    if (
                        incoming.asset_type == AssetType.OPTION
                        and "contract_multiplier" in explicit
                    ):
                        working.contract_multiplier = incoming.contract_multiplier
                        owned.add("contract_multiplier")
                else:
                    if "quantity" in explicit:
                        cash_like = is_cash_like_holding(working.asset_id, working.asset_type)
                        base_dec = validate_holding_quantity(
                            working_qty_dec[identity],
                            is_cash_like=cash_like,
                            field_name="quantity",
                        )
                        delta_dec = validate_holding_quantity(
                            incoming.exact_quantity,
                            is_cash_like=cash_like,
                            field_name="quantity",
                        )
                        with localcontext() as ctx:
                            ctx.prec = 80
                            sum_dec = base_dec + delta_dec
                        validate_holding_quantity(
                            sum_dec,
                            is_cash_like=cash_like,
                            field_name="quantity",
                        )
                        working_qty_dec[identity] = sum_dec
                        working.quantity = sum_dec
                        working._quantity_from_float = False
                        owned.add("quantity")
                if (
                    "asset_name" in explicit
                    and incoming.asset_name
                    and incoming.asset_name != working.asset_name
                ):
                    working.asset_name = incoming.asset_name
                    owned.add("asset_name")

            targets: List[tuple[HoldingTarget, dict[str, Any]]] = []
            for identity, desired in working_by_identity.items():
                owned_fields = owned_by_identity.get(identity)
                if not owned_fields:
                    continue
                target = HoldingTarget.from_holdings(
                    base=original_by_identity.get(identity),
                    target=desired,
                    owned_fields=owned_fields,
                )
                overrides: dict[str, Any] = {}
                if "quantity" in owned_fields:
                    overrides["quantity"] = working_qty_dec[identity]
                if "avg_cost" in owned_fields:
                    overrides["avg_cost"] = working_avg_dec[identity]
                targets.append((target, overrides))
            targets.sort(key=lambda item: item[0].identity)

            now_utc = utc_now_iso()
            now_legacy = format_holding_date(bj_now_naive())
            updated = 0
            created = 0
            expected = []
            for target, overrides in targets:
                self._apply_holding_target_in_tx(
                    conn,
                    target,
                    now_utc=now_utc,
                    now_legacy=now_legacy,
                    preloaded_by_identity=preloaded_by_identity,
                    exact_overrides=overrides,
                    proof_bindings=expected,
                )
                if target.base_record_id is not None:
                    updated += 1
                else:
                    created += 1
            # Check the entire final set after every write: a later row's
            # trigger can change an earlier row after its immediate readback.
            self._prove_bulk_targets(conn, expected)
            if updated or created:
                bump_write_seq(conn)
            return {
                "mode": mode,
                "updated": updated,
                "created": created,
                "preloaded_accounts": accounts,
            }

    def update_holding_quantity(
        self,
        asset_id: str,
        account: str,
        quantity_change: float | Decimal | str,
        broker: str,
    ) -> Holding:
        identity = HoldingIdentity(asset_id, account, broker)
        change_dec = parse_strict_decimal(quantity_change, field_name="quantity_change")
        with self._conn_manager.write_transaction() as conn:
            live_row, holding = self._load_identity_row_in_tx(conn, identity)
            if not holding or not holding.record_id or live_row is None:
                raise ValueError(f"holding not found: {identity}")
            cash_like = is_cash_like_holding(holding.asset_id, holding.asset_type)
            validate_holding_quantity(change_dec, is_cash_like=cash_like, field_name="quantity_change")
            current_dec = validate_holding_quantity(
                live_row["quantity"],
                is_cash_like=cash_like,
                field_name="quantity",
            )
            with localcontext() as ctx:
                ctx.prec = 80
                new_dec = current_dec + change_dec
            if new_dec < Decimal("0"):
                raise ValueError(
                    "holding quantity would become negative: "
                    f"asset_id={identity.asset_id}, current={live_row['quantity']}, change={quantity_change}"
                )
            validate_holding_quantity(new_dec, is_cash_like=cash_like, field_name="quantity")
            now_utc = utc_now_iso()
            now_legacy = format_holding_date(bj_now_naive())
            cursor = conn.execute(
                """
                UPDATE holdings
                SET quantity = ?, legacy_updated_at = ?, updated_at_utc = ?,
                    row_version = row_version + 1
                WHERE record_id = ? AND row_version = ?
                """,
                (
                    canonical_decimal_text(new_dec, field_name="quantity"),
                    now_legacy,
                    now_utc,
                    holding.record_id,
                    int(live_row["row_version"]),
                ),
            )
            if cursor.rowcount != 1:
                raise HoldingMutationConflictError(
                    f"holding concurrent update conflict for {holding.record_id}"
                )
            sync_holding_source_timestamps(conn, holding.record_id, now_legacy, created=False)
            bump_write_seq(conn)
            updated_row = conn.execute(
                "SELECT * FROM holdings WHERE record_id = ?",
                (holding.record_id,),
            ).fetchone()
            assert updated_row is not None
            return canonical_holding(
                _convert_raw_holdings(
                    [_row_to_raw_holding_record(updated_row, fetched_at=datetime.now(UTC))]
                )[0]
            )

    def patch_holding_record(
        self,
        patch: HoldingRepairPatch,
        *,
        refresh_account_cache: bool = True,
    ) -> RawHoldingRecord:
        if not isinstance(patch, HoldingRepairPatch):
            raise TypeError("patch_holding_record requires HoldingRepairPatch")
        with self._conn_manager.write_transaction() as conn:
            base_records = self._raw_holdings_in_conn(conn, record_id=patch.record_id)
            if len(base_records) != 1:
                raise RuntimeError(
                    f"holding patch lookup did not return one record: {patch.record_id}"
                )
            base_fields = base_records[0].canonical_fields()
            current_identity = HoldingIdentity(
                base_fields.get("asset_id"),
                base_fields.get("account"),
                base_fields.get("broker"),
            )
            if (
                current_identity != patch.identity
                or raw_holding_state_digest(patch.record_id, base_fields) != patch.base_digest
            ):
                raise HoldingMutationConflictError(f"holding repair base changed: {patch.identity}")

            merged_fields = {**base_fields, **dict(patch.values)}
            resolved_type = str(merged_fields.get("asset_type") or "").strip().lower()
            AssetType(resolved_type)
            _validate_asset_class(merged_fields.get("asset_class"))
            _validate_industry(merged_fields.get("industry"))
            _validate_target_numeric_domains(
                asset_id=str(merged_fields.get("asset_id") or "").strip(),
                asset_type=resolved_type,
                quantity=merged_fields.get("quantity"),
                avg_cost=merged_fields.get("avg_cost") if merged_fields.get("avg_cost") not in (None, "") else None,
                contract_multiplier=merged_fields.get("contract_multiplier"),
            )

            now_utc = utc_now_iso()
            now_legacy = format_holding_date(bj_now_naive())
            updates = dict(patch.values)
            if "asset_type" in updates:
                updates["asset_type"] = resolved_type
            if "asset_class" in updates:
                updates["asset_class"] = _validate_asset_class(updates["asset_class"])
            updates["data_source"] = "repair"
            updates["legacy_updated_at"] = now_legacy
            if _table_has_column(conn, "holdings", "legacy_updated_at_raw_json"):
                updates["legacy_updated_at_raw_json"] = encode_source_timestamp(now_legacy)[1]
            updates["updated_at_utc"] = now_utc
            set_clauses = [f"{col} = ?" for col in updates]
            set_clauses.append("row_version = row_version + 1")
            conn.execute(
                f"UPDATE holdings SET {', '.join(set_clauses)} WHERE record_id = ?",
                [*updates.values(), patch.record_id],
            )
            bump_write_seq(conn)
            readback = self._raw_holdings_in_conn(conn, record_id=patch.record_id)
            assert len(readback) == 1
            return readback[0]

    def delete_holding_if_zero(self, asset_id: str, account: str, broker: str) -> bool:
        identity = HoldingIdentity(asset_id, account, broker)
        with self._conn_manager.write_transaction() as conn:
            live_row = conn.execute(
                "SELECT record_id, quantity, row_version FROM holdings "
                "WHERE account = ? AND broker = ? AND asset_id = ?",
                (identity.account, identity.broker, identity.asset_id),
            ).fetchone()
            if live_row is None:
                return False
            qty_dec = parse_strict_decimal(live_row["quantity"], field_name="quantity")
            if qty_dec != Decimal("0"):
                return False
            record_id = str(live_row["record_id"] or "").strip()
            if not record_id:
                raise RuntimeError(f"holding delete target lacks record_id: {identity}")
            cursor = conn.execute(
                "DELETE FROM holdings WHERE record_id = ? AND row_version = ?",
                (record_id, int(live_row["row_version"])),
            )
            if cursor.rowcount == 1:
                bump_write_seq(conn)
                return True
            return False

    def delete_holding_target_if_zero(self, target: HoldingTarget) -> bool:
        if not isinstance(target, HoldingTarget):
            raise TypeError("delete_holding_target_if_zero requires HoldingTarget")
        if target.base_record_id is None:
            raise ValueError("holding zero-delete target requires an existing base")
        target_qty = parse_strict_decimal(target.values["quantity"], field_name="quantity")
        if target_qty != Decimal("0"):
            raise ValueError("holding zero-delete target quantity must be zero")
        with self._conn_manager.write_transaction() as conn:
            live_row, holding = self._load_identity_row_in_tx(conn, target.identity)
            if holding is None or live_row is None:
                raise HoldingMutationConflictError(
                    f"holding zero-delete base disappeared: {target.identity}"
                )
            self._verify_sqlite_base_binding(
                live_row=live_row,
                current=holding,
                identity=target.identity,
                base_record_id=target.base_record_id,
                base_digest=target.base_digest,
                base_row_version=target.base_row_version,
                base_exact_digest=target.base_exact_digest,
                label="holding zero-delete",
            )
            live_qty = parse_strict_decimal(live_row["quantity"], field_name="quantity")
            if live_qty != Decimal("0"):
                raise HoldingMutationConflictError(
                    f"holding zero-delete base is not zero: {target.identity}"
                )
            cursor = conn.execute(
                "DELETE FROM holdings WHERE record_id = ? AND row_version = ?",
                (target.base_record_id, int(live_row["row_version"])),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"holding delete was not confirmed: record_id={target.base_record_id}")
            bump_write_seq(conn)
            return True

    def delete_holding_by_record_id(self, record_id: str) -> bool:
        resolved_record_id = str(record_id or "").strip()
        if not resolved_record_id:
            raise ValueError("record_id is required")
        with self._conn_manager.write_transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM holdings WHERE record_id = ?",
                (resolved_record_id,),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"holding delete lookup did not return one record: {resolved_record_id}"
                )
            bump_write_seq(conn)
            return True

    # ========== Native Decimal & Effect-Receipt APIs (zero float intermediate) ==========

    def get_holding_decimal_row(self, record_id: str) -> Optional[dict[str, Any]]:
        cleaned = str(record_id or "").strip()
        if not cleaned:
            raise ValueError("record_id is required")
        with self._conn_manager.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM holdings WHERE record_id = ?",
                (cleaned,),
            ).fetchone()
        return _row_to_decimal_dict(row) if row is not None else None

    def find_holding_decimal_row(
        self,
        *,
        account: str,
        broker: str,
        asset_id: str,
    ) -> Optional[dict[str, Any]]:
        with self._conn_manager.read_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM holdings
                WHERE account = ? AND broker = ? AND asset_id = ?
                """,
                (str(account), str(broker), str(asset_id)),
            ).fetchone()
        return _row_to_decimal_dict(row) if row is not None else None

    def list_holding_decimal_rows(
        self,
        *,
        account: Optional[str] = None,
        broker: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if account is not None:
            clauses.append("account = ?")
            params.append(str(account))
        if broker is not None:
            clauses.append("broker = ?")
            params.append(str(broker))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._conn_manager.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM holdings{where} ORDER BY account ASC, broker ASC, asset_id ASC",
                params,
            ).fetchall()
        return [_row_to_decimal_dict(row) for row in rows]

    def create_holding_decimal(
        self,
        *,
        account: str,
        broker: str,
        asset_id: str,
        asset_name: str,
        asset_type: str | AssetType,
        quantity: Decimal | str | int,
        currency: str,
        avg_cost: Optional[Decimal | str | int] = None,
        contract_multiplier: Optional[int] = None,
        asset_class: Optional[str | AssetClass] = None,
        industry: Optional[str | Industry] = None,
        tag: Sequence[str] = (),
        data_source: str = "manual",
        record_id: Optional[str] = None,
        online_sync_at_utc: Optional[str] = None,
        manual_snapshot_at_utc: Optional[str] = None,
        snapshot_as_of: Optional[str] = None,
        source_snapshot_id: Optional[str] = None,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        """Insert one holding with pure Decimal precision (never passing through float)."""
        if data_source not in _VALID_DATA_SOURCES:
            raise ValueError(f"invalid data_source: {data_source!r}")
        resolved_type = (
            asset_type.value if isinstance(asset_type, AssetType) else str(asset_type).strip().lower()
        )
        AssetType(resolved_type)
        resolved_currency = str(currency or "").strip().upper()
        if not resolved_currency.isascii() or not resolved_currency.isalpha() or not 3 <= len(resolved_currency) <= 5:
            raise ValueError(f"invalid currency: {currency!r}")
        qty_text, avg_text, mult_int = _validate_target_numeric_domains(
            asset_id=str(asset_id).strip(),
            asset_type=resolved_type,
            quantity=quantity,
            avg_cost=avg_cost,
            contract_multiplier=contract_multiplier,
        )
        resolved_class = _validate_asset_class(asset_class)
        resolved_industry = _validate_industry(industry)
        resolved_record_id = (
            str(record_id).strip() if record_id is not None else f"hld_{uuid.uuid4().hex[:16]}"
        )
        if not resolved_record_id:
            raise ValueError("record_id must be non-empty")

        with self._conn_manager.write_transaction() as conn:
            now_utc = utc_now_iso()
            now_legacy = format_holding_date(bj_now_naive())
            cleaned_account = ensure_account_in_tx(conn, account, now_utc=now_utc)
            conn.execute(
                """
                INSERT INTO holdings(
                    record_id, account, broker, asset_id, asset_name, asset_type,
                    quantity, avg_cost, contract_multiplier, currency,
                    asset_class, industry, tag_json, data_source,
                    online_sync_at_utc, manual_snapshot_at_utc,
                    snapshot_as_of, source_snapshot_id,
                    row_version, legacy_created_at, legacy_updated_at,
                    created_at_utc, updated_at_utc, imported_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, NULL)
                """,
                (
                    resolved_record_id,
                    cleaned_account,
                    str(broker).strip(),
                    str(asset_id).strip(),
                    str(asset_name).strip(),
                    resolved_type,
                    qty_text,
                    avg_text,
                    mult_int,
                    resolved_currency,
                    resolved_class,
                    resolved_industry,
                    _dump_tag_json(list(tag)),
                    data_source,
                    online_sync_at_utc,
                    manual_snapshot_at_utc,
                    snapshot_as_of,
                    source_snapshot_id,
                    now_legacy,
                    now_legacy,
                    now_utc,
                    now_utc,
                ),
            )
            sync_holding_source_timestamps(conn, resolved_record_id, now_legacy, created=True)
            created = _row_to_decimal_dict(
                conn.execute("SELECT * FROM holdings WHERE record_id = ?", (resolved_record_id,)).fetchone()
            )
            record_audit_log_in_tx(
                conn,
                entity_type="holding",
                record_id=resolved_record_id,
                account=cleaned_account,
                action="create",
                actor=actor,
                before=None,
                after=created,
                reason=reason,
                created_at_utc=now_utc,
            )
            bump_write_seq(conn)
            return created

    def update_holding_decimal(
        self,
        record_id: str,
        *,
        expected_row_version: Optional[int] = None,
        quantity: Any = _UNSET,
        avg_cost: Any = _UNSET,
        contract_multiplier: Any = _UNSET,
        asset_name: Any = _UNSET,
        asset_type: Any = _UNSET,
        broker: Any = _UNSET,
        currency: Any = _UNSET,
        asset_class: Any = _UNSET,
        industry: Any = _UNSET,
        tag: Any = _UNSET,
        data_source: Any = _UNSET,
        online_sync_at_utc: Any = _UNSET,
        manual_snapshot_at_utc: Any = _UNSET,
        snapshot_as_of: Any = _UNSET,
        source_snapshot_id: Any = _UNSET,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        """Update one holding with exact Decimal validation and SQL row_version bump."""
        cleaned_id = str(record_id or "").strip()
        if not cleaned_id:
            raise ValueError("record_id is required")

        with self._conn_manager.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM holdings WHERE record_id = ?",
                (cleaned_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"holding not found: {cleaned_id}")
            before = _row_to_decimal_dict(row)
            if expected_row_version is not None and before["row_version"] != int(expected_row_version):
                raise HoldingMutationConflictError(
                    f"holding row_version mismatch for {cleaned_id}: "
                    f"expected={expected_row_version}, actual={before['row_version']}"
                )

            resolved_type = (
                (asset_type.value if isinstance(asset_type, AssetType) else str(asset_type).strip().lower())
                if asset_type is not _UNSET
                else before["asset_type"]
            )
            AssetType(resolved_type)
            eff_qty = before["quantity"] if quantity is _UNSET else quantity
            eff_avg = before["avg_cost"] if avg_cost is _UNSET else avg_cost
            eff_mult = (
                before["contract_multiplier"]
                if contract_multiplier is _UNSET
                else contract_multiplier
            )
            qty_text, avg_text, mult_int = _validate_target_numeric_domains(
                asset_id=before["asset_id"],
                asset_type=resolved_type,
                quantity=eff_qty,
                avg_cost=eff_avg,
                contract_multiplier=eff_mult,
            )

            updates: dict[str, Any] = {}
            if quantity is not _UNSET:
                updates["quantity"] = qty_text
            if avg_cost is not _UNSET:
                updates["avg_cost"] = avg_text
            if contract_multiplier is not _UNSET:
                updates["contract_multiplier"] = mult_int
            if asset_name is not _UNSET:
                text = str(asset_name or "").strip()
                if not text:
                    raise ValueError("asset_name must be non-empty")
                updates["asset_name"] = text
            if asset_type is not _UNSET:
                updates["asset_type"] = resolved_type
            if broker is not _UNSET:
                text = str(broker or "").strip()
                if not text:
                    raise ValueError("broker must be non-empty")
                updates["broker"] = text
            if currency is not _UNSET:
                cur = str(currency or "").strip().upper()
                if not cur.isascii() or not cur.isalpha() or not 3 <= len(cur) <= 5:
                    raise ValueError(f"invalid currency: {currency!r}")
                updates["currency"] = cur
            if asset_class is not _UNSET:
                updates["asset_class"] = _validate_asset_class(asset_class)
            if industry is not _UNSET:
                updates["industry"] = _validate_industry(industry)
            if tag is not _UNSET:
                updates["tag_json"] = _dump_tag_json(tag)
            if data_source is not _UNSET:
                if data_source not in _VALID_DATA_SOURCES:
                    raise ValueError(f"invalid data_source: {data_source!r}")
                updates["data_source"] = data_source
            if online_sync_at_utc is not _UNSET:
                updates["online_sync_at_utc"] = online_sync_at_utc
            if manual_snapshot_at_utc is not _UNSET:
                updates["manual_snapshot_at_utc"] = manual_snapshot_at_utc
            if snapshot_as_of is not _UNSET:
                updates["snapshot_as_of"] = snapshot_as_of
            if source_snapshot_id is not _UNSET:
                updates["source_snapshot_id"] = source_snapshot_id

            now_utc = utc_now_iso()
            now_legacy = format_holding_date(bj_now_naive())
            updates["legacy_updated_at"] = now_legacy
            if _table_has_column(conn, "holdings", "legacy_updated_at_raw_json"):
                updates["legacy_updated_at_raw_json"] = encode_source_timestamp(now_legacy)[1]
            updates["updated_at_utc"] = now_utc
            set_clauses = [f"{col} = ?" for col in updates]
            set_clauses.append("row_version = row_version + 1")

            where = "record_id = ?"
            params = [*updates.values(), cleaned_id]
            if expected_row_version is not None:
                where += " AND row_version = ?"
                params.append(int(expected_row_version))
            cursor = conn.execute(f"UPDATE holdings SET {', '.join(set_clauses)} WHERE {where}", params)
            if cursor.rowcount != 1:
                raise HoldingMutationConflictError(
                    f"holding update conflict for {cleaned_id}"
                )
            after = _row_to_decimal_dict(
                conn.execute("SELECT * FROM holdings WHERE record_id = ?", (cleaned_id,)).fetchone()
            )
            record_audit_log_in_tx(
                conn,
                entity_type="holding",
                record_id=cleaned_id,
                account=before["account"],
                action="update",
                actor=actor,
                before=before,
                after=after,
                reason=reason,
                created_at_utc=now_utc,
            )
            bump_write_seq(conn)
            return after

    def apply_cash_effect_atomic(
        self,
        *,
        effect_id: str,
        effect_version: int,
        preview_hash: str,
        targets: Sequence[Mapping[str, Any]],
        preconditions: Sequence[Mapping[str, Any]],
        futu_posting_account: Optional[str] = None,
        futu_posting_reference: Optional[str] = None,
    ) -> dict[str, Any]:
        """Atomically verify preconditions, mutate CASH rows, and insert effect_apply_receipts."""
        cleaned_effect_id = str(effect_id or "").strip()
        if not cleaned_effect_id:
            raise ValueError("effect_id must be non-empty")
        if isinstance(effect_version, bool) or int(effect_version) < 1:
            raise ValueError("effect_version must be an integer >= 1")
        cleaned_preview_hash = str(preview_hash or "").strip()
        if len(cleaned_preview_hash) != 64:
            raise ValueError("preview_hash must be a 64-char sha256 digest")
        if len(targets) != len(preconditions):
            raise ValueError("targets and preconditions must have identical length")
        if not targets:
            raise ValueError("apply_cash_effect_atomic requires at least one target")

        # Validate every target & precondition shape strictly before touching the database.
        validated_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for idx, (target, pre) in enumerate(zip(targets, preconditions)):
            if not isinstance(target, Mapping) or not isinstance(pre, Mapping):
                raise ValueError(f"target/precondition #{idx} must be mappings")
            if set(pre.keys()) != {"exists", "record_id", "row_version"}:
                raise ValueError(
                    f"precondition #{idx} must contain exact keys "
                    "{{'exists', 'record_id', 'row_version'}}, got {sorted(pre.keys())}"
                )
            exists_raw = pre["exists"]
            if type(exists_raw) is not bool:
                raise ValueError(f"precondition #{idx} 'exists' must be a boolean")
            if exists_raw:
                raw_rid = pre["record_id"]
                raw_ver = pre["row_version"]
                if not isinstance(raw_rid, str) or not raw_rid.strip():
                    raise ValueError(f"precondition #{idx} exists=True requires non-empty record_id")
                if type(raw_ver) is not int or raw_ver < 1:
                    raise ValueError(f"precondition #{idx} exists=True requires integer row_version >= 1")
                normalized_pre = {
                    "exists": True,
                    "record_id": raw_rid.strip(),
                    "row_version": raw_ver,
                }
            else:
                if pre["record_id"] is not None or pre["row_version"] is not None:
                    raise ValueError(
                        f"precondition #{idx} exists=False requires record_id=None and row_version=None"
                    )
                normalized_pre = {
                    "exists": False,
                    "record_id": None,
                    "row_version": None,
                }

            account = str(target.get("account") or "").strip()
            broker = str(target.get("broker") or "").strip()
            asset_id = str(target.get("asset_id") or "").strip()
            currency = str(target.get("currency") or "").strip().upper()
            if not account or not broker or not asset_id or not currency:
                raise ValueError(f"target #{idx} requires non-empty account, broker, asset_id, currency")
            expected_currency = _CASH_ASSET_CURRENCY.get(asset_id)
            if expected_currency is None:
                raise ValueError(
                    f"cash effect target #{idx} must reference a supported CASH asset_id "
                    f"({sorted(_CASH_ASSET_CURRENCY)}), got {asset_id!r}"
                )
            if currency != expected_currency:
                raise ValueError(
                    f"cash effect target #{idx} currency mismatch for {asset_id}: "
                    f"expected={expected_currency}, actual={currency}"
                )
            if "asset_type" in target and target["asset_type"] is not None:
                raw_type = (
                    target["asset_type"].value
                    if isinstance(target["asset_type"], AssetType)
                    else str(target["asset_type"]).strip().lower()
                )
                if raw_type != AssetType.CASH.value:
                    raise ValueError(
                        f"cash effect target #{idx} asset_type must be 'cash', got {target['asset_type']!r}"
                    )
            asset_name = str(target.get("asset_name") or f"{currency} Cash").strip()
            qty_dec = validate_holding_quantity(
                target["quantity"],
                is_cash_like=True,
                field_name="quantity",
            )
            qty_text = canonical_decimal_text(qty_dec, field_name="quantity")
            validated_pairs.append(
                (
                    {
                        "account": account,
                        "broker": broker,
                        "asset_id": asset_id,
                        "currency": currency,
                        "asset_name": asset_name,
                        "qty_text": qty_text,
                    },
                    normalized_pre,
                )
            )

        with self._conn_manager.write_transaction() as conn:
            now_utc = utc_now_iso()
            now_legacy = format_holding_date(bj_now_naive())
            applied_summary: list[dict[str, Any]] = []

            for target_info, pre_info in validated_pairs:
                account = target_info["account"]
                broker = target_info["broker"]
                asset_id = target_info["asset_id"]
                currency = target_info["currency"]
                asset_name = target_info["asset_name"]
                qty_text = target_info["qty_text"]
                exists = pre_info["exists"]

                live_row = conn.execute(
                    """
                    SELECT record_id, row_version, asset_type, currency FROM holdings
                    WHERE account = ? AND broker = ? AND asset_id = ?
                    """,
                    (account, broker, asset_id),
                ).fetchone()
                account_broker_rows = conn.execute(
                    "SELECT DISTINCT broker FROM holdings WHERE account = ?",
                    (account,),
                ).fetchall()
                existing_account_brokers = [
                    str(r["broker"]) for r in account_broker_rows if r["broker"] and str(r["broker"]).strip()
                ]
                broker_conflicts = find_account_broker_conflicts(
                    normalize_broker_identity(broker),
                    existing_account_brokers,
                )
                if broker_conflicts:
                    raise HoldingMutationConflictError(
                        f"cash effect broker {broker!r} conflicts with existing holding broker(s) "
                        f"in account {account!r}: "
                        + ", ".join(item["existing_broker"] for item in broker_conflicts)
                    )

                if exists:
                    expected_rid = pre_info["record_id"]
                    expected_ver = pre_info["row_version"]
                    if (
                        live_row is None
                        or str(live_row["record_id"]) != expected_rid
                        or int(live_row["row_version"]) != expected_ver
                    ):
                        raise HoldingMutationConflictError(
                            f"cash effect precondition failed for ({account}, {broker}, {asset_id}): "
                            f"expected=({expected_rid}, v{expected_ver}), "
                            f"actual={tuple(live_row) if live_row is not None else None}"
                        )
                    live_type = str(live_row["asset_type"] or "").strip().lower()
                    live_currency = str(live_row["currency"] or "").strip().upper()
                    if live_type != AssetType.CASH.value or live_currency != currency:
                        raise ValueError(
                            f"cash effect target row is not a matching CASH holding: "
                            f"record_id={expected_rid}, asset_type={live_type!r}, currency={live_currency!r}"
                        )
                    cursor = conn.execute(
                        """
                        UPDATE holdings
                        SET quantity = ?, data_source = 'cash_flow_effect',
                            legacy_updated_at = ?, updated_at_utc = ?,
                            row_version = row_version + 1
                        WHERE record_id = ? AND row_version = ?
                          AND lower(asset_type) = 'cash' AND upper(currency) = ?
                        """,
                        (qty_text, now_legacy, now_utc, expected_rid, expected_ver, currency),
                    )
                    if cursor.rowcount != 1:
                        raise HoldingMutationConflictError(
                            f"cash effect concurrent update conflict for {expected_rid}"
                        )
                    sync_holding_source_timestamps(conn, expected_rid, now_legacy, created=False)
                    applied_summary.append({
                        "account": account,
                        "broker": broker,
                        "asset_id": asset_id,
                        "record_id": expected_rid,
                        "quantity": qty_text,
                        "new_row_version": expected_ver + 1,
                        "operation": "update",
                    })
                else:
                    if live_row is not None:
                        raise HoldingMutationConflictError(
                            f"cash effect insert precondition failed: row already exists for "
                            f"({account}, {broker}, {asset_id}) record_id={live_row['record_id']}"
                        )
                    ensure_account_in_tx(conn, account, now_utc=now_utc)
                    new_rid = f"hld_{uuid.uuid4().hex[:16]}"
                    conn.execute(
                        """
                        INSERT INTO holdings(
                            record_id, account, broker, asset_id, asset_name, asset_type,
                            quantity, avg_cost, contract_multiplier, currency,
                            asset_class, industry, tag_json, data_source,
                            row_version, legacy_created_at, legacy_updated_at,
                            created_at_utc, updated_at_utc, imported_at_utc
                        ) VALUES (?, ?, ?, ?, ?, 'cash', ?, NULL, NULL, ?, '现金', '现金', '[]',
                                  'cash_flow_effect', 1, ?, ?, ?, ?, NULL)
                        """,
                        (
                            new_rid,
                            account,
                            broker,
                            asset_id,
                            asset_name,
                            qty_text,
                            currency,
                            now_legacy,
                            now_legacy,
                            now_utc,
                            now_utc,
                        ),
                    )
                    sync_holding_source_timestamps(conn, new_rid, now_legacy, created=True)
                    applied_summary.append({
                        "account": account,
                        "broker": broker,
                        "asset_id": asset_id,
                        "record_id": new_rid,
                        "quantity": qty_text,
                        "new_row_version": 1,
                        "operation": "insert",
                    })

            conn.execute(
                """
                INSERT INTO effect_apply_receipts(
                    effect_id, effect_version, preview_hash, targets_applied_json,
                    futu_posting_account, futu_posting_reference, applied_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cleaned_effect_id,
                    int(effect_version),
                    cleaned_preview_hash,
                    json.dumps(applied_summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    futu_posting_account,
                    futu_posting_reference,
                    now_utc,
                ),
            )
            write_seq = bump_write_seq(conn)
            return {
                "effect_id": cleaned_effect_id,
                "effect_version": int(effect_version),
                "preview_hash": cleaned_preview_hash,
                "targets_applied": applied_summary,
                "futu_posting_account": futu_posting_account,
                "futu_posting_reference": futu_posting_reference,
                "applied_at_utc": now_utc,
                "write_seq": write_seq,
            }

    def get_effect_apply_receipt(self, effect_id: str) -> Optional[dict[str, Any]]:
        cleaned = str(effect_id or "").strip()
        if not cleaned:
            return None
        with self._conn_manager.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM effect_apply_receipts WHERE effect_id = ?",
                (cleaned,),
            ).fetchone()
        if row is None:
            return None
        return {
            "effect_id": str(row["effect_id"]),
            "effect_version": int(row["effect_version"]),
            "preview_hash": str(row["preview_hash"]),
            "targets_applied": json.loads(row["targets_applied_json"]),
            "futu_posting_account": row["futu_posting_account"],
            "futu_posting_reference": row["futu_posting_reference"],
            "applied_at_utc": str(row["applied_at_utc"]),
        }
