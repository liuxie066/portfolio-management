"""Manual non-direct holding snapshot editing service (preview -> explicit confirm).

Implements v7 §3.1, §4.3, & §5.3:
- Strict ``dry_run=True, confirm=False`` default: any request where ``dry_run=True``
  (including ``dry_run=True, confirm=True``) or ``confirm=False`` performs ZERO
  writes to ``portfolio.sqlite3``, ``holding_audit_log``, workflow DBs, or JSONL.
- End-to-end pure ``Decimal`` validation and storage (zero ``float`` intermediate).
- Shared NFKC broker policy enforcement: rejects Futu (all aliases & ``futu_sync``
  rows), unknown brokers, and same-account width/case/whitespace collisions.
- Enforces monotonic lock order ``host-quiesce.lock (LOCK_SH) -> account-write ->
  holding-record-write -> BEGIN IMMEDIATE`` with atomic ``row_version`` bump,
  ``manual_snapshot_at_utc`` update, audit logging, and ``write_seq`` increment.
- ``batch_snapshot`` binds full ``(account, broker)`` ``broker_set_digest`` and
  ``manages_cash`` into ``preview_hash`` and re-verifies inside ``BEGIN IMMEDIATE``
  (returning ``409 SNAPSHOT_PREVIEW_STALE`` on any drift).
- Rejects conflicting manual edits against CASH rows with an unresolved
  ``applying`` cash-flow effect (``409 EFFECT_APPLYING_IN_PROGRESS``).
"""
from __future__ import annotations

from src.storage.sqlite.connection import _table_has_column, encode_source_timestamp, sync_holding_source_timestamps

from contextlib import ExitStack
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import sqlite3
from typing import Any, Iterable, Mapping, Optional, Sequence
import uuid

from src.app.cash_flow_effect_store import CashFlowEffectStore, UNRESOLVED_STATES
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.domain.broker_policy import (
    BrokerPolicyError,
    evaluate_manual_holding_broker_policy,
    evaluate_manual_holding_patch_broker_policy,
    normalize_broker_identity,
)
from src.domain.holding_dates import format_holding_date
from src.domain.holding_values import canonical_holding_number
from src.models import AssetClass, AssetType, FUTU_PENDING_ASSET_ID, Industry
from src.process_lock import (
    account_lock_key,
    holding_record_lock_key,
    host_quiesce_shared,
    process_lock,
)
from src.storage.sqlite.connection import (
    NumericDomainError,
    canonical_decimal_text,
    is_cash_like_holding,
    utc_now_iso,
    validate_contract_multiplier,
    validate_holding_quantity,
    validate_price_or_cost,
)
from src.storage.sqlite.migrations import bump_write_seq
from src.storage.sqlite.repositories.accounts import record_audit_log_in_tx
from src.storage.sqlite.repositories.holdings import _row_to_decimal_dict
from src.time_utils import bj_now_naive


_UNSET = object()
_CASH_ASSET_BY_CURRENCY = {
    "CNY": "CNY-CASH",
    "USD": "USD-CASH",
    "HKD": "HKD-CASH",
}
_RESERVED_CASH_ASSET_CURRENCIES = {
    asset_id: currency for currency, asset_id in _CASH_ASSET_BY_CURRENCY.items()
}


class ManualHoldingError(ValueError):
    """Structured error for manual holding create/update/batch-snapshot flows."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.status_code = int(status_code)
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "status_code": self.status_code,
            "error": str(self),
            **({"details": dict(self.details)} if self.details else {}),
        }


def _normalized_cash_identity(account: str, broker: str, asset_id: str) -> tuple[str, str, str]:
    """Normalize (account, broker, asset_id) via shared NFKC/casefold/wrapper broker identity."""
    ident = normalize_broker_identity(broker)
    broker_key = (
        "futu"
        if ident.scope == "futu"
        else (ident.canonical_key or str(broker or "").strip().casefold())
    )
    return (str(account or "").strip(), broker_key, str(asset_id or "").strip().upper())


def _extract_effect_brokers_for_account(
    store: CashFlowEffectStore,
    account_id: str,
) -> set[str]:
    """Collect broker names referenced by active/unresolved effects touching account_id."""
    brokers: set[str] = set()
    active_effects = store.list_effects(
        latest_only=True,
        states=set(UNRESOLVED_STATES),
    )
    for eff in active_effects:
        source = eff.get("source") or {}
        src_acc = str(source.get("account") or eff.get("account") or "").strip()
        src_brk = str(source.get("broker") or eff.get("broker") or "").strip()
        if src_acc == account_id and src_brk:
            brokers.add(src_brk)
        if eff.get("effect_kind") == "cash_flow":
            previous = store.get_previous_applied(eff["effect_id"])
            if previous:
                prev_source = previous.get("source") or {}
                prev_acc = str(prev_source.get("account") or previous.get("account") or "").strip()
                prev_brk = str(prev_source.get("broker") or previous.get("broker") or "").strip()
                if prev_acc == account_id and prev_brk:
                    brokers.add(prev_brk)
        raw_before = eff.get("before")
        before_items = (
            raw_before
            if isinstance(raw_before, list)
            else ([raw_before] if isinstance(raw_before, Mapping) else [])
        )
        for item in before_items:
            if isinstance(item, Mapping):
                b_acc = str(item.get("account") or "").strip()
                b_brk = str(item.get("broker") or "").strip()
                if b_acc == account_id and b_brk:
                    brokers.add(b_brk)
        for target in eff.get("targets") or ():
            if isinstance(target, Mapping):
                t_acc = str(target.get("account") or "").strip()
                t_brk = str(target.get("broker") or "").strip()
                if t_acc == account_id and t_brk:
                    brokers.add(t_brk)
    return brokers


def _sha256_canonical(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_iso_date_str(value: Any, *, field_name: str = "snapshot_as_of") -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()
    if len(text) != 10:
        raise ManualHoldingError(
            f"{field_name} must be YYYY-MM-DD, got {value!r}",
            code="INVALID_HOLDING_PAYLOAD",
            status_code=422,
            details={"field": field_name},
        )
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ManualHoldingError(
            f"{field_name} must be a valid YYYY-MM-DD date, got {value!r}",
            code="INVALID_HOLDING_PAYLOAD",
            status_code=422,
            details={"field": field_name},
        ) from exc
    return parsed.isoformat()


def _normalize_asset_type(value: Any) -> str:
    resolved = (
        value.value if isinstance(value, AssetType) else str(value or "").strip().lower()
    )
    try:
        AssetType(resolved)
    except ValueError as exc:
        raise ManualHoldingError(
            f"invalid asset_type: {value!r}",
            code="INVALID_HOLDING_PAYLOAD",
            status_code=422,
            details={"field": "asset_type"},
        ) from exc
    return resolved


def _normalize_currency(value: Any) -> str:
    cur = str(value or "").strip().upper()
    if not cur.isascii() or not cur.isalpha() or not 3 <= len(cur) <= 5:
        raise ManualHoldingError(
            f"invalid currency: {value!r}",
            code="INVALID_HOLDING_PAYLOAD",
            status_code=422,
            details={"field": "currency"},
        )
    return cur


def _normalize_optional_asset_class(value: Any) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, AssetClass):
        return value.value
    text = str(value).strip()
    try:
        return AssetClass(text).value
    except ValueError as exc:
        raise ManualHoldingError(
            f"invalid asset_class: {value!r}",
            code="INVALID_HOLDING_PAYLOAD",
            status_code=422,
            details={"field": "asset_class"},
        ) from exc


def _normalize_optional_industry(value: Any) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, Industry):
        return value.value
    text = str(value).strip()
    try:
        return Industry(text).value
    except ValueError as exc:
        raise ManualHoldingError(
            f"invalid industry: {value!r}",
            code="INVALID_HOLDING_PAYLOAD",
            status_code=422,
            details={"field": "industry"},
        ) from exc


def _normalize_tags(tag: Any) -> list[str]:
    if tag is None:
        return []
    if isinstance(tag, (str, bytes, bytearray)):
        raise ManualHoldingError(
            "tag must be a sequence of strings",
            code="INVALID_HOLDING_PAYLOAD",
            status_code=422,
            details={"field": "tag"},
        )
    cleaned: list[str] = []
    for item in tag:
        text = str(item or "").strip()
        if text:
            cleaned.append(text)
    return cleaned


def _validate_cash_holding_identity(
    *,
    asset_id: str,
    asset_type: str,
    currency: str,
) -> None:
    """Enforce read-side CASH and reserved pending asset_id / asset_type / currency contracts before persistence."""
    upper_id = asset_id.upper()
    if upper_id == FUTU_PENDING_ASSET_ID:
        if asset_id != FUTU_PENDING_ASSET_ID:
            raise ManualHoldingError(
                f"reserved pending asset_id must use canonical {FUTU_PENDING_ASSET_ID!r}, got {asset_id!r}",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
                details={
                    "field": "asset_id",
                    "asset_id": asset_id,
                    "expected_asset_id": FUTU_PENDING_ASSET_ID,
                },
            )
        if asset_type != AssetType.OTHER.value:
            raise ManualHoldingError(
                f"reserved pending asset_id {FUTU_PENDING_ASSET_ID!r} requires asset_type='other', got {asset_type!r}",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
                details={
                    "field": "asset_type",
                    "asset_id": asset_id,
                    "asset_type": asset_type,
                    "expected_asset_type": AssetType.OTHER.value,
                },
            )
        if currency != "CNY":
            raise ManualHoldingError(
                f"reserved pending asset_id {FUTU_PENDING_ASSET_ID!r} requires currency='CNY', got {currency!r}",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
                details={
                    "field": "currency",
                    "asset_id": asset_id,
                    "currency": currency,
                    "expected_currency": "CNY",
                },
            )
        return
    if asset_type != AssetType.CASH.value:
        if upper_id in _RESERVED_CASH_ASSET_CURRENCIES:
            raise ManualHoldingError(
                f"reserved cash asset_id {asset_id!r} requires asset_type='cash', got {asset_type!r}",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
                details={
                    "field": "asset_type",
                    "asset_id": asset_id,
                    "asset_type": asset_type,
                    "expected_asset_type": AssetType.CASH.value,
                },
            )
        return
    if asset_id not in _RESERVED_CASH_ASSET_CURRENCIES:
        raise ManualHoldingError(
            f"unsupported cash asset_id {asset_id!r}; expected one of {sorted(_RESERVED_CASH_ASSET_CURRENCIES)}",
            code="INVALID_HOLDING_PAYLOAD",
            status_code=422,
            details={
                "field": "asset_id",
                "asset_id": asset_id,
                "supported_cash_asset_ids": sorted(_RESERVED_CASH_ASSET_CURRENCIES),
            },
        )
    expected_currency = _RESERVED_CASH_ASSET_CURRENCIES[asset_id]
    if currency != expected_currency:
        raise ManualHoldingError(
            f"cash asset_id {asset_id!r} requires currency={expected_currency!r}, got {currency!r}",
            code="INVALID_HOLDING_PAYLOAD",
            status_code=422,
            details={
                "field": "currency",
                "asset_id": asset_id,
                "currency": currency,
                "expected_currency": expected_currency,
            },
        )


def _validate_holding_numbers(
    *,
    asset_id: str,
    asset_type: str,
    quantity: Any,
    avg_cost: Any,
    contract_multiplier: Any,
) -> tuple[str, Optional[str], Optional[int]]:
    cash_like = is_cash_like_holding(asset_id, asset_type)
    qty_dec = validate_holding_quantity(quantity, is_cash_like=cash_like, field_name="quantity")
    qty_text = canonical_decimal_text(qty_dec, field_name="quantity")
    avg_text: Optional[str] = None
    if avg_cost is not None and not (isinstance(avg_cost, str) and not avg_cost.strip()):
        avg_dec = validate_price_or_cost(avg_cost, field_name="avg_cost", allow_zero=True)
        avg_text = canonical_decimal_text(avg_dec, field_name="avg_cost")
    mult_int: Optional[int] = None
    if contract_multiplier is not None and not (
        isinstance(contract_multiplier, str) and not contract_multiplier.strip()
    ):
        mult_int = validate_contract_multiplier(
            contract_multiplier,
            field_name="contract_multiplier",
        )
    if asset_type == AssetType.OPTION.value:
        if mult_int is None:
            raise ManualHoldingError(
                "option holdings require a positive integer contract_multiplier",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
                details={
                    "field": "contract_multiplier",
                    "asset_type": asset_type,
                },
            )
        if qty_dec != qty_dec.to_integral_value():
            raise ManualHoldingError(
                f"option holdings require an integer contract quantity, got {qty_text!r}",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
                details={
                    "field": "quantity",
                    "asset_type": asset_type,
                    "quantity": qty_text,
                },
            )
    else:
        if mult_int is not None and mult_int != 1:
            raise ManualHoldingError(
                f"contract_multiplier={mult_int} is only permitted for option holdings, "
                f"not asset_type={asset_type!r}",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
                details={
                    "field": "contract_multiplier",
                    "asset_type": asset_type,
                    "contract_multiplier": mult_int,
                },
            )
        mult_int = None
    return qty_text, avg_text, mult_int


def _canonical_row_for_digest(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "record_id": str(row["record_id"]),
        "row_version": int(row["row_version"]),
        "asset_id": str(row["asset_id"]),
        "asset_name": str(row["asset_name"]),
        "asset_type": str(row["asset_type"]),
        "quantity": canonical_holding_number(Decimal(str(row["quantity"]))),
        "avg_cost": (
            canonical_holding_number(Decimal(str(row["avg_cost"])))
            if row.get("avg_cost") is not None
            else None
        ),
        "contract_multiplier": (
            row["contract_multiplier"]
            if row.get("contract_multiplier") is not None
            else None
        ),
        "currency": str(row["currency"]).upper(),
        "asset_class": row.get("asset_class"),
        "industry": row.get("industry"),
        "tag": list(row.get("tag") or ()),
        "data_source": str(row.get("data_source") or "manual"),
    }


def _serialize_holding_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Serialize a SQLite decimal holding row with exact canonical Decimal text fields."""
    out = dict(row)
    if out.get("quantity") is not None:
        out["quantity"] = canonical_holding_number(Decimal(str(out["quantity"])))
    if out.get("avg_cost") is not None:
        out["avg_cost"] = canonical_holding_number(Decimal(str(out["avg_cost"])))
    return out


def _compute_broker_set_digest(rows: Sequence[Mapping[str, Any]]) -> str:
    ordered = sorted(
        (_canonical_row_for_digest(row) for row in rows),
        key=lambda item: (item["asset_id"], item["record_id"]),
    )
    return _sha256_canonical(ordered)


class ManualHoldingService:
    """Service for manual non-direct holding CRUD & atomic batch-snapshot edits."""

    def __init__(
        self,
        *,
        storage: Any,
        evidence_store: Optional[FutuSyncEvidenceStore] = None,
        effect_store: Optional[CashFlowEffectStore] = None,
    ) -> None:
        self.storage = storage
        self.evidence_store = evidence_store or FutuSyncEvidenceStore()
        self.effect_store = effect_store

    def _require_sqlite_storage(self) -> None:
        if (
            getattr(self.storage, "backend_name", None) != "sqlite"
            or not hasattr(self.storage, "holdings")
            or not hasattr(self.storage, "accounts")
        ):
            raise ManualHoldingError(
                "manual holding editing requires the SQLite primary storage backend",
                code="UNSUPPORTED_STORAGE_BACKEND",
                status_code=501,
                details={"backend": getattr(self.storage, "backend_name", None)},
            )

    def _quiesce_data_dir(self):
        return self.storage.connection_manager.quiesce_data_dir

    def _resolve_effect_store(self) -> Optional[CashFlowEffectStore]:
        if self.effect_store is not None:
            return self.effect_store
        db_path = CashFlowEffectStore.resolve_db_path()
        if not db_path.exists():
            return None
        return CashFlowEffectStore(db_path=db_path, read_only=True)

    def _assert_no_applying_cash_effect(
        self,
        identities: Iterable[tuple[str, str, str]],
    ) -> None:
        """Reject conflicting manual CASH writes while any matching effect is applying or compensation_pending."""
        cash_identity_map: dict[tuple[str, str, str], tuple[str, str, str]] = {}
        for acc, brk, aid in identities:
            if str(aid or "").strip().upper() in set(_CASH_ASSET_BY_CURRENCY.values()):
                norm_key = _normalized_cash_identity(acc, brk, aid)
                cash_identity_map.setdefault(norm_key, (acc, brk, aid))
        if not cash_identity_map:
            return
        store = self._resolve_effect_store()
        if store is None:
            return
        protected_effects = store.list_effects(
            latest_only=True,
            states={"applying", "compensation_pending"},
        )
        for eff in protected_effects:
            eff_identities: set[tuple[str, str, str]] = set()
            source = eff.get("source") or {}
            src_ccy = str(source.get("currency") or eff.get("currency") or "").upper()
            src_aid = _CASH_ASSET_BY_CURRENCY.get(src_ccy)
            if src_aid:
                eff_identities.add(_normalized_cash_identity(
                    str(source.get("account") or eff.get("account") or ""),
                    str(source.get("broker") or eff.get("broker") or ""),
                    src_aid,
                ))
            if eff.get("effect_kind") == "cash_flow":
                previous = store.get_previous_applied(eff["effect_id"])
                if previous:
                    prev_source = previous.get("source") or {}
                    prev_ccy = str(prev_source.get("currency") or previous.get("currency") or "").upper()
                    prev_aid = _CASH_ASSET_BY_CURRENCY.get(prev_ccy)
                    if prev_aid:
                        eff_identities.add(_normalized_cash_identity(
                            str(prev_source.get("account") or previous.get("account") or ""),
                            str(prev_source.get("broker") or previous.get("broker") or ""),
                            prev_aid,
                        ))
            raw_before = eff.get("before")
            before_items = (
                raw_before
                if isinstance(raw_before, list)
                else ([raw_before] if isinstance(raw_before, Mapping) else [])
            )
            for item in before_items:
                if isinstance(item, Mapping) and item.get("asset_id"):
                    eff_identities.add(_normalized_cash_identity(
                        str(item.get("account") or ""),
                        str(item.get("broker") or ""),
                        str(item.get("asset_id") or ""),
                    ))
            for target in eff.get("targets") or ():
                if isinstance(target, Mapping):
                    eff_identities.add(_normalized_cash_identity(
                        str(target.get("account") or ""),
                        str(target.get("broker") or ""),
                        str(target.get("asset_id") or ""),
                    ))
            conflict_keys = set(cash_identity_map) & eff_identities
            if conflict_keys:
                sample = cash_identity_map[sorted(conflict_keys)[0]]
                raise ManualHoldingError(
                    f"CASH holding {sample} has an unresolved {eff['state']} effect {eff['effect_id']}; "
                    "recover or resolve the effect before manual edits",
                    code="EFFECT_APPLYING_IN_PROGRESS",
                    status_code=409,
                    details={
                        "effect_id": eff["effect_id"],
                        "state": eff["state"],
                        "account": sample[0],
                        "broker": sample[1],
                        "asset_id": sample[2],
                    },
                )

    def _require_active_account(self, account_id: str) -> dict[str, Any]:
        cleaned = str(account_id or "").strip()
        if not cleaned:
            raise ManualHoldingError(
                "account_id is required",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
            )
        row = self.storage.accounts.get_account(cleaned)
        if row is None:
            raise ManualHoldingError(
                f"account not found: {cleaned}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
                details={"account_id": cleaned},
            )
        if row["status"] == "archived":
            raise ManualHoldingError(
                f"archived account cannot accept manual holding writes: {cleaned}",
                code="ACCOUNT_ARCHIVED",
                status_code=409,
                details={"account_id": cleaned},
            )
        return row

    def _account_brokers_in_conn(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        *,
        exclude_record_id: Optional[str] = None,
    ) -> list[str]:
        if exclude_record_id is not None:
            rows = conn.execute(
                "SELECT DISTINCT broker FROM holdings WHERE account = ? AND record_id != ?",
                (account_id, exclude_record_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT DISTINCT broker FROM holdings WHERE account = ?",
                (account_id,),
            ).fetchall()
        brokers: set[str] = {str(r["broker"]) for r in rows if r["broker"]}
        cf_rows = conn.execute(
            "SELECT DISTINCT broker FROM cash_flow WHERE account = ?",
            (account_id,),
        ).fetchall()
        for r in cf_rows:
            if r["broker"] and str(r["broker"]).strip():
                brokers.add(str(r["broker"]).strip())
        store = self._resolve_effect_store()
        if store is not None:
            brokers.update(_extract_effect_brokers_for_account(store, account_id))
        return sorted(brokers)

    def _account_brokers(
        self,
        account_id: str,
        *,
        exclude_record_id: Optional[str] = None,
    ) -> list[str]:
        with self.storage.connection_manager.read_connection() as conn:
            return self._account_brokers_in_conn(
                conn,
                account_id,
                exclude_record_id=exclude_record_id,
            )

    def _is_row_editable(
        self,
        row: Mapping[str, Any],
        *,
        manages_cash: bool,
    ) -> tuple[bool, Optional[str]]:
        try:
            evaluate_manual_holding_broker_policy(
                raw_broker=row["broker"],
                manages_cash=manages_cash,
                existing_brokers=(),
                existing_row_data_source=row.get("data_source"),
            )
            return True, None
        except BrokerPolicyError as exc:
            return False, exc.code

    # ========== Read holdings with exact Decimal text + editable_by_manual ==========

    def list_account_holdings(
        self,
        account_id: str,
        *,
        include_zero: bool = False,
    ) -> dict[str, Any]:
        self._require_sqlite_storage()
        cleaned = str(account_id or "").strip()
        acc = self.storage.accounts.get_account(cleaned) if cleaned else None
        if acc is None:
            raise ManualHoldingError(
                f"account not found: {account_id!r}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
                details={"account_id": account_id},
            )
        manages_cash = bool(self.evidence_store.manages_cash(cleaned))
        raw_rows = self.storage.holdings.list_holding_decimal_rows(account=cleaned)
        items: list[dict[str, Any]] = []
        for row in raw_rows:
            if not include_zero and Decimal(str(row["quantity"])) == 0:
                continue
            editable, readonly_reason = self._is_row_editable(row, manages_cash=manages_cash)
            items.append({
                **_serialize_holding_row(row),
                "editable_by_manual": editable and acc["status"] == "active",
                "readonly_reason": (
                    "ACCOUNT_ARCHIVED" if acc["status"] != "active" else readonly_reason
                ),
            })
        return {
            "success": True,
            "account_id": cleaned,
            "online_sync_at_utc": acc["online_sync_at_utc"],
            "manual_snapshot_at_utc": acc["manual_snapshot_at_utc"],
            "holdings": items,
            "count": len(items),
        }

    # ========== Single Holding Create ==========

    def create_holding(
        self,
        *,
        account_id: str,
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
        snapshot_as_of: Optional[str | date] = None,
        dry_run: bool = True,
        confirm: bool = False,
        actor: str = "manual_api",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        self._require_sqlite_storage()
        if not dry_run and not confirm:
            raise ManualHoldingError(
                "creating a holding with dry_run=False requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )

        self._require_active_account(account_id)
        cleaned_asset_id = str(asset_id or "").strip()
        cleaned_asset_name = str(asset_name or "").strip()
        if not cleaned_asset_id or not cleaned_asset_name:
            raise ManualHoldingError(
                "asset_id and asset_name must be non-empty",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
            )
        resolved_type = _normalize_asset_type(asset_type)
        resolved_currency = _normalize_currency(currency)
        _validate_cash_holding_identity(
            asset_id=cleaned_asset_id,
            asset_type=resolved_type,
            currency=resolved_currency,
        )
        resolved_class = _normalize_optional_asset_class(asset_class)
        resolved_industry = _normalize_optional_industry(industry)
        resolved_tags = _normalize_tags(tag)
        resolved_as_of = (
            _parse_iso_date_str(snapshot_as_of) if snapshot_as_of is not None else None
        )
        qty_text, avg_text, mult_int = _validate_holding_numbers(
            asset_id=cleaned_asset_id,
            asset_type=resolved_type,
            quantity=quantity,
            avg_cost=avg_cost,
            contract_multiplier=contract_multiplier,
        )

        manages_cash = bool(self.evidence_store.manages_cash(account_id))
        existing_brokers = self._account_brokers(account_id)
        decision = evaluate_manual_holding_broker_policy(
            raw_broker=broker,
            manages_cash=manages_cash,
            existing_brokers=existing_brokers,
        )
        canonical_broker = decision.canonical_broker

        if (
            self.storage.holdings.find_holding_decimal_row(
                account=account_id,
                broker=canonical_broker,
                asset_id=cleaned_asset_id,
            )
            is not None
        ):
            raise ManualHoldingError(
                f"holding already exists for ({account_id}, {canonical_broker}, {cleaned_asset_id})",
                code="HOLDING_ALREADY_EXISTS",
                status_code=409,
                details={
                    "account": account_id,
                    "broker": canonical_broker,
                    "asset_id": cleaned_asset_id,
                },
            )
        self._assert_no_applying_cash_effect([(account_id, canonical_broker, cleaned_asset_id)])

        planned = {
            "account": account_id,
            "broker": canonical_broker,
            "asset_id": cleaned_asset_id,
            "asset_name": cleaned_asset_name,
            "asset_type": resolved_type,
            "quantity": qty_text,
            "avg_cost": avg_text,
            "contract_multiplier": mult_int,
            "currency": resolved_currency,
            "asset_class": resolved_class,
            "industry": resolved_industry,
            "tag": resolved_tags,
            "data_source": "manual",
            "snapshot_as_of": resolved_as_of,
        }
        if dry_run:
            return {
                "success": True,
                "dry_run": True,
                "applied": False,
                "action": "create",
                "holding": planned,
            }

        with ExitStack() as stack:
            stack.enter_context(host_quiesce_shared(data_dir=self._quiesce_data_dir()))
            stack.enter_context(
                process_lock(account_lock_key(account_id), data_dir=self._quiesce_data_dir())
            )
            with self.storage.connection_manager.write_transaction() as conn:
                # Re-verify inside lock + transaction
                acc_row = conn.execute(
                    "SELECT status FROM accounts WHERE account_id = ?",
                    (account_id,),
                ).fetchone()
                if acc_row is None:
                    raise ManualHoldingError(
                        f"account not found: {account_id}",
                        code="ACCOUNT_NOT_FOUND",
                        status_code=404,
                    )
                if str(acc_row["status"]) == "archived":
                    raise ManualHoldingError(
                        f"archived account cannot accept manual holding writes: {account_id}",
                        code="ACCOUNT_ARCHIVED",
                        status_code=409,
                    )
                live_brokers = self._account_brokers_in_conn(conn, account_id)
                evaluate_manual_holding_broker_policy(
                    raw_broker=broker,
                    manages_cash=bool(self.evidence_store.manages_cash(account_id)),
                    existing_brokers=live_brokers,
                )
                dup = conn.execute(
                    "SELECT record_id FROM holdings WHERE account = ? AND broker = ? AND asset_id = ?",
                    (account_id, canonical_broker, cleaned_asset_id),
                ).fetchone()
                if dup is not None:
                    raise ManualHoldingError(
                        f"holding already exists for ({account_id}, {canonical_broker}, {cleaned_asset_id})",
                        code="HOLDING_ALREADY_EXISTS",
                        status_code=409,
                    )
                self._assert_no_applying_cash_effect([(account_id, canonical_broker, cleaned_asset_id)])

                now_utc = utc_now_iso()
                now_legacy = format_holding_date(bj_now_naive())
                new_record_id = f"hld_{uuid.uuid4().hex[:16]}"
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
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', NULL, ?, ?, NULL, 1, ?, ?, ?, ?, NULL)
                    """,
                    (
                        new_record_id,
                        account_id,
                        canonical_broker,
                        cleaned_asset_id,
                        cleaned_asset_name,
                        resolved_type,
                        qty_text,
                        avg_text,
                        mult_int,
                        resolved_currency,
                        resolved_class,
                        resolved_industry,
                        json.dumps(resolved_tags, ensure_ascii=False, separators=(",", ":")),
                        now_utc,
                        resolved_as_of,
                        now_legacy,
                        now_legacy,
                        now_utc,
                        now_utc,
                    ),
                )
                sync_holding_source_timestamps(conn, new_record_id, now_legacy, created=True)
                conn.execute(
                    "UPDATE accounts SET manual_snapshot_at_utc = ?, updated_at_utc = ? WHERE account_id = ?",
                    (now_utc, now_utc, account_id),
                )
                created = _serialize_holding_row(
                    _row_to_decimal_dict(
                        conn.execute("SELECT * FROM holdings WHERE record_id = ?", (new_record_id,)).fetchone()
                    )
                )
                record_audit_log_in_tx(
                    conn,
                    entity_type="holding",
                    record_id=new_record_id,
                    account=account_id,
                    action="manual_create",
                    actor=actor,
                    before=None,
                    after=created,
                    reason=reason,
                    created_at_utc=now_utc,
                )
                write_seq = bump_write_seq(conn)

        return {
            "success": True,
            "dry_run": False,
            "applied": True,
            "action": "create",
            "holding": created,
            "write_seq": write_seq,
        }

    # ========== Single Holding Patch ==========

    def update_holding(
        self,
        record_id: str,
        *,
        expected_row_version: int,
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
        snapshot_as_of: Any = _UNSET,
        dry_run: bool = True,
        confirm: bool = False,
        actor: str = "manual_api",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        self._require_sqlite_storage()
        if not dry_run and not confirm:
            raise ManualHoldingError(
                "updating a holding with dry_run=False requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )
        if isinstance(expected_row_version, bool) or not isinstance(expected_row_version, int) or expected_row_version < 1:
            raise ManualHoldingError(
                "expected_row_version must be an integer >= 1",
                code="INVALID_HOLDING_PAYLOAD",
                status_code=422,
                details={"field": "expected_row_version"},
            )

        cleaned_id = str(record_id or "").strip()
        before = self.storage.holdings.get_holding_decimal_row(cleaned_id) if cleaned_id else None
        if before is None:
            raise ManualHoldingError(
                f"holding not found: {record_id!r}",
                code="HOLDING_NOT_FOUND",
                status_code=404,
                details={"record_id": record_id},
            )
        account_id = before["account"]
        self._require_active_account(account_id)
        if int(before["row_version"]) != expected_row_version:
            raise ManualHoldingError(
                f"holding row_version mismatch for {cleaned_id}: "
                f"expected={expected_row_version}, actual={before['row_version']}",
                code="HOLDING_VERSION_CONFLICT",
                status_code=409,
                details={
                    "record_id": cleaned_id,
                    "expected_row_version": expected_row_version,
                    "actual_row_version": int(before["row_version"]),
                },
            )

        manages_cash = bool(self.evidence_store.manages_cash(account_id))
        existing_brokers = self._account_brokers(account_id, exclude_record_id=cleaned_id)
        target_broker_raw = None if broker is _UNSET else broker
        decision = evaluate_manual_holding_patch_broker_policy(
            current_broker=before["broker"],
            current_data_source=before["data_source"],
            target_broker=target_broker_raw,
            manages_cash=manages_cash,
            existing_brokers=existing_brokers,
        )
        canonical_target_broker = decision.canonical_broker

        resolved_type = (
            _normalize_asset_type(asset_type)
            if asset_type is not _UNSET
            else before["asset_type"]
        )
        resolved_currency = (
            _normalize_currency(currency)
            if currency is not _UNSET
            else str(before["currency"]).strip().upper()
        )
        _validate_cash_holding_identity(
            asset_id=before["asset_id"],
            asset_type=resolved_type,
            currency=resolved_currency,
        )
        eff_qty = before["quantity"] if quantity is _UNSET else quantity
        eff_avg = before["avg_cost"] if avg_cost is _UNSET else avg_cost
        eff_mult = (
            before["contract_multiplier"]
            if contract_multiplier is _UNSET
            else contract_multiplier
        )
        qty_text, avg_text, mult_int = _validate_holding_numbers(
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
        if contract_multiplier is not _UNSET or (
            resolved_type != AssetType.OPTION.value and before["contract_multiplier"] is not None
        ):
            updates["contract_multiplier"] = mult_int
        if asset_name is not _UNSET:
            text = str(asset_name or "").strip()
            if not text:
                raise ManualHoldingError(
                    "asset_name must be non-empty",
                    code="INVALID_HOLDING_PAYLOAD",
                    status_code=422,
                )
            updates["asset_name"] = text
        if asset_type is not _UNSET:
            updates["asset_type"] = resolved_type
        if broker is not _UNSET:
            updates["broker"] = canonical_target_broker
        if currency is not _UNSET:
            updates["currency"] = resolved_currency
        if asset_class is not _UNSET:
            updates["asset_class"] = _normalize_optional_asset_class(asset_class)
        if industry is not _UNSET:
            updates["industry"] = _normalize_optional_industry(industry)
        if tag is not _UNSET:
            updates["tag"] = _normalize_tags(tag)
        if snapshot_as_of is not _UNSET:
            updates["snapshot_as_of"] = (
                _parse_iso_date_str(snapshot_as_of) if snapshot_as_of is not None else None
            )

        self._assert_no_applying_cash_effect([
            (account_id, before["broker"], before["asset_id"]),
            (account_id, canonical_target_broker, before["asset_id"]),
        ])

        before_ser = _serialize_holding_row(before)
        preview_after = {
            **before_ser,
            **updates,
            "data_source": "manual",
            "row_version": int(before["row_version"]) + 1,
        }
        if dry_run:
            return {
                "success": True,
                "dry_run": True,
                "applied": False,
                "action": "update",
                "record_id": cleaned_id,
                "before": before_ser,
                "after": preview_after,
                "changes": updates,
            }

        with ExitStack() as stack:
            stack.enter_context(host_quiesce_shared(data_dir=self._quiesce_data_dir()))
            stack.enter_context(
                process_lock(account_lock_key(account_id), data_dir=self._quiesce_data_dir())
            )
            stack.enter_context(
                process_lock(holding_record_lock_key(cleaned_id), data_dir=self._quiesce_data_dir())
            )
            with self.storage.connection_manager.write_transaction() as conn:
                live_row = conn.execute(
                    "SELECT * FROM holdings WHERE record_id = ?",
                    (cleaned_id,),
                ).fetchone()
                if live_row is None:
                    raise ManualHoldingError(
                        f"holding not found: {cleaned_id}",
                        code="HOLDING_NOT_FOUND",
                        status_code=404,
                    )
                live_before = _row_to_decimal_dict(live_row)
                if int(live_before["row_version"]) != expected_row_version:
                    raise ManualHoldingError(
                        f"holding row_version mismatch for {cleaned_id}: "
                        f"expected={expected_row_version}, actual={live_before['row_version']}",
                        code="HOLDING_VERSION_CONFLICT",
                        status_code=409,
                    )
                live_brokers = self._account_brokers_in_conn(
                    conn,
                    account_id,
                    exclude_record_id=cleaned_id,
                )
                evaluate_manual_holding_patch_broker_policy(
                    current_broker=live_before["broker"],
                    current_data_source=live_before["data_source"],
                    target_broker=target_broker_raw,
                    manages_cash=bool(self.evidence_store.manages_cash(account_id)),
                    existing_brokers=live_brokers,
                )
                self._assert_no_applying_cash_effect([
                    (account_id, live_before["broker"], live_before["asset_id"]),
                    (account_id, canonical_target_broker, live_before["asset_id"]),
                ])

                now_utc = utc_now_iso()
                now_legacy = format_holding_date(bj_now_naive())
                db_updates: dict[str, Any] = {}
                for k, v in updates.items():
                    if k == "tag":
                        db_updates["tag_json"] = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
                    else:
                        db_updates[k] = v
                db_updates["data_source"] = "manual"
                db_updates["manual_snapshot_at_utc"] = now_utc
                db_updates["legacy_updated_at"] = now_legacy
                if _table_has_column(conn, "holdings", "legacy_updated_at_raw_json"):
                    db_updates["legacy_updated_at_raw_json"] = encode_source_timestamp(now_legacy)[1]
                db_updates["updated_at_utc"] = now_utc

                set_clauses = [f"{col} = ?" for col in db_updates]
                set_clauses.append("row_version = row_version + 1")
                try:
                    cursor = conn.execute(
                        f"UPDATE holdings SET {', '.join(set_clauses)} "
                        "WHERE record_id = ? AND row_version = ?",
                        [*db_updates.values(), cleaned_id, expected_row_version],
                    )
                except sqlite3.IntegrityError as exc:
                    raise ManualHoldingError(
                        f"holding identity conflict on update for {cleaned_id}: {exc}",
                        code="HOLDING_ALREADY_EXISTS",
                        status_code=409,
                    ) from exc
                if cursor.rowcount != 1:
                    raise ManualHoldingError(
                        f"holding row_version conflict for {cleaned_id}",
                        code="HOLDING_VERSION_CONFLICT",
                        status_code=409,
                    )
                conn.execute(
                    "UPDATE accounts SET manual_snapshot_at_utc = ?, updated_at_utc = ? WHERE account_id = ?",
                    (now_utc, now_utc, account_id),
                )
                after = _serialize_holding_row(
                    _row_to_decimal_dict(
                        conn.execute("SELECT * FROM holdings WHERE record_id = ?", (cleaned_id,)).fetchone()
                    )
                )
                live_before_ser = _serialize_holding_row(live_before)
                record_audit_log_in_tx(
                    conn,
                    entity_type="holding",
                    record_id=cleaned_id,
                    account=account_id,
                    action="manual_update",
                    actor=actor,
                    before=live_before_ser,
                    after=after,
                    reason=reason,
                    created_at_utc=now_utc,
                )
                write_seq = bump_write_seq(conn)

        return {
            "success": True,
            "dry_run": False,
            "applied": True,
            "action": "update",
            "record_id": cleaned_id,
            "before": live_before_ser,
            "after": after,
            "write_seq": write_seq,
        }

    # ========== Batch Snapshot Atomic Replace / Diff ==========

    def _normalize_batch_items(
        self,
        items: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        seen_asset_ids: set[str] = set()
        for idx, raw in enumerate(items):
            if not isinstance(raw, Mapping):
                raise ManualHoldingError(
                    f"batch item #{idx} must be a mapping",
                    code="INVALID_HOLDING_PAYLOAD",
                    status_code=422,
                )
            aid = str(raw.get("asset_id") or "").strip()
            aname = str(raw.get("asset_name") or "").strip()
            if not aid or not aname:
                raise ManualHoldingError(
                    f"batch item #{idx} requires non-empty asset_id and asset_name",
                    code="INVALID_HOLDING_PAYLOAD",
                    status_code=422,
                )
            if aid in seen_asset_ids:
                raise ManualHoldingError(
                    f"duplicate asset_id in batch snapshot: {aid!r}",
                    code="DUPLICATE_BATCH_ASSET",
                    status_code=422,
                    details={"asset_id": aid},
                )
            seen_asset_ids.add(aid)
            atype = _normalize_asset_type(raw.get("asset_type"))
            ccy = _normalize_currency(raw.get("currency"))
            _validate_cash_holding_identity(
                asset_id=aid,
                asset_type=atype,
                currency=ccy,
            )
            qty_text, avg_text, mult_int = _validate_holding_numbers(
                asset_id=aid,
                asset_type=atype,
                quantity=raw.get("quantity"),
                avg_cost=raw.get("avg_cost"),
                contract_multiplier=raw.get("contract_multiplier"),
            )
            normalized.append({
                "asset_id": aid,
                "asset_name": aname,
                "asset_type": atype,
                "quantity": qty_text,
                "avg_cost": avg_text,
                "contract_multiplier": mult_int,
                "currency": ccy,
                "asset_class": _normalize_optional_asset_class(raw.get("asset_class")),
                "industry": _normalize_optional_industry(raw.get("industry")),
                "tag": _normalize_tags(raw.get("tag")),
            })
        normalized.sort(key=lambda item: item["asset_id"])
        return normalized

    @staticmethod
    def _compute_batch_preview_hash(
        *,
        account_id: str,
        canonical_broker: str,
        snapshot_as_of: str,
        zero_missing_in_broker: bool,
        targets: Sequence[Mapping[str, Any]],
        broker_set_digest: str,
        manages_cash: bool,
    ) -> str:
        payload = {
            "contract": "pm.manual_batch_snapshot.v1",
            "account": account_id,
            "broker": canonical_broker,
            "snapshot_as_of": snapshot_as_of,
            "zero_missing_in_broker": bool(zero_missing_in_broker),
            "targets": list(targets),
            "broker_set_digest": broker_set_digest,
            "manages_cash": bool(manages_cash),
        }
        return _sha256_canonical(payload)

    @staticmethod
    def _plan_batch_diff(
        *,
        current_rows: Sequence[Mapping[str, Any]],
        targets: Sequence[Mapping[str, Any]],
        zero_missing_in_broker: bool,
    ) -> dict[str, list[dict[str, Any]]]:
        current_by_asset = {str(r["asset_id"]): dict(r) for r in current_rows}
        target_asset_ids: set[str] = set()
        to_create: list[dict[str, Any]] = []
        to_update: list[dict[str, Any]] = []
        unchanged: list[dict[str, Any]] = []
        to_zero: list[dict[str, Any]] = []

        compared_fields = (
            "asset_name",
            "asset_type",
            "quantity",
            "avg_cost",
            "contract_multiplier",
            "currency",
            "asset_class",
            "industry",
            "tag",
        )
        for target in targets:
            aid = target["asset_id"]
            target_asset_ids.add(aid)
            existing = current_by_asset.get(aid)
            if existing is None:
                to_create.append(dict(target))
                continue
            existing_canon = _canonical_row_for_digest(existing)
            changed = any(existing_canon[f] != target[f] for f in compared_fields)
            if changed:
                to_update.append({
                    "record_id": existing["record_id"],
                    "row_version": int(existing["row_version"]),
                    "before": existing,
                    "target": dict(target),
                })
            else:
                unchanged.append({
                    "record_id": existing["record_id"],
                    "row_version": int(existing["row_version"]),
                    "asset_id": aid,
                })

        if zero_missing_in_broker:
            for aid in sorted(current_by_asset):
                if aid in target_asset_ids:
                    continue
                existing = current_by_asset[aid]
                if Decimal(str(existing["quantity"])) != 0:
                    to_zero.append({
                        "record_id": existing["record_id"],
                        "row_version": int(existing["row_version"]),
                        "asset_id": aid,
                        "before": existing,
                    })

        return {
            "to_create": to_create,
            "to_update": to_update,
            "unchanged": unchanged,
            "to_zero": to_zero,
        }

    def batch_snapshot(
        self,
        *,
        account_id: str,
        broker: str,
        items: Sequence[Mapping[str, Any]],
        snapshot_as_of: str | date,
        zero_missing_in_broker: bool = False,
        dry_run: bool = True,
        confirm: bool = False,
        preview_hash: Optional[str] = None,
        actor: str = "manual_api",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        """Atomic full-set batch snapshot revision with lock-verified preview_hash CAS."""
        self._require_sqlite_storage()
        if not dry_run:
            if not confirm:
                raise ManualHoldingError(
                    "batch_snapshot with dry_run=False requires explicit confirm=True",
                    code="CONFIRMATION_REQUIRED",
                    status_code=400,
                )
            if not preview_hash or not str(preview_hash).strip():
                raise ManualHoldingError(
                    "batch_snapshot confirm requires preview_hash from dry_run preview",
                    code="CONFIRMATION_REQUIRED",
                    status_code=400,
                )

        self._require_active_account(account_id)
        resolved_as_of = _parse_iso_date_str(snapshot_as_of)
        normalized_targets = self._normalize_batch_items(items)

        manages_cash = bool(self.evidence_store.manages_cash(account_id))
        existing_brokers = self._account_brokers(account_id)
        decision = evaluate_manual_holding_broker_policy(
            raw_broker=broker,
            manages_cash=manages_cash,
            existing_brokers=existing_brokers,
        )
        canonical_broker = decision.canonical_broker

        current_rows = self.storage.holdings.list_holding_decimal_rows(
            account=account_id,
            broker=canonical_broker,
        )
        # Ensure no existing row in this broker set is futu_sync protected
        for existing in current_rows:
            if existing.get("data_source") == "futu_sync":
                raise BrokerPolicyError(
                    f"broker {canonical_broker!r} contains futu_sync row {existing['record_id']}",
                    code="FUTU_MANAGED_HOLDING_READONLY",
                    status_code=409,
                )

        broker_set_digest = _compute_broker_set_digest(current_rows)
        computed_preview_hash = self._compute_batch_preview_hash(
            account_id=account_id,
            canonical_broker=canonical_broker,
            snapshot_as_of=resolved_as_of,
            zero_missing_in_broker=zero_missing_in_broker,
            targets=normalized_targets,
            broker_set_digest=broker_set_digest,
            manages_cash=manages_cash,
        )
        diff = self._plan_batch_diff(
            current_rows=current_rows,
            targets=normalized_targets,
            zero_missing_in_broker=zero_missing_in_broker,
        )

        mutated_cash_identities = [
            (account_id, canonical_broker, item["asset_id"])
            for item in diff["to_create"]
        ] + [
            (account_id, canonical_broker, item["target"]["asset_id"])
            for item in diff["to_update"]
        ] + [
            (account_id, canonical_broker, item["asset_id"])
            for item in diff["to_zero"]
        ]
        self._assert_no_applying_cash_effect(mutated_cash_identities)

        if dry_run:
            return {
                "success": True,
                "dry_run": True,
                "applied": False,
                "account_id": account_id,
                "broker": canonical_broker,
                "snapshot_as_of": resolved_as_of,
                "zero_missing_in_broker": bool(zero_missing_in_broker),
                "broker_set_digest": broker_set_digest,
                "preview_hash": computed_preview_hash,
                "diff": {
                    "create_count": len(diff["to_create"]),
                    "update_count": len(diff["to_update"]),
                    "zero_count": len(diff["to_zero"]),
                    "unchanged_count": len(diff["unchanged"]),
                    "to_create": diff["to_create"],
                    "to_update": [
                        {
                            "record_id": u["record_id"],
                            "row_version": u["row_version"],
                            "asset_id": u["target"]["asset_id"],
                            "before": u["before"],
                            "target": u["target"],
                        }
                        for u in diff["to_update"]
                    ],
                    "to_zero": [
                        {
                            "record_id": z["record_id"],
                            "row_version": z["row_version"],
                            "asset_id": z["asset_id"],
                            "before": z["before"],
                        }
                        for z in diff["to_zero"]
                    ],
                    "unchanged": diff["unchanged"],
                },
            }

        expected_hash = str(preview_hash).strip()
        with ExitStack() as stack:
            stack.enter_context(host_quiesce_shared(data_dir=self._quiesce_data_dir()))
            stack.enter_context(
                process_lock(account_lock_key(account_id), data_dir=self._quiesce_data_dir())
            )
            with self.storage.connection_manager.write_transaction() as conn:
                acc_row = conn.execute(
                    "SELECT status FROM accounts WHERE account_id = ?",
                    (account_id,),
                ).fetchone()
                if acc_row is None:
                    raise ManualHoldingError(
                        f"account not found: {account_id}",
                        code="ACCOUNT_NOT_FOUND",
                        status_code=404,
                    )
                if str(acc_row["status"]) == "archived":
                    raise ManualHoldingError(
                        f"archived account cannot accept manual holding writes: {account_id}",
                        code="ACCOUNT_ARCHIVED",
                        status_code=409,
                    )
                live_manages_cash = bool(self.evidence_store.manages_cash(account_id))
                live_brokers = self._account_brokers_in_conn(conn, account_id)
                evaluate_manual_holding_broker_policy(
                    raw_broker=broker,
                    manages_cash=live_manages_cash,
                    existing_brokers=live_brokers,
                )
                live_raw_rows = conn.execute(
                    """
                    SELECT * FROM holdings
                    WHERE account = ? AND broker = ?
                    ORDER BY asset_id ASC, record_id ASC
                    """,
                    (account_id, canonical_broker),
                ).fetchall()
                live_rows = [_row_to_decimal_dict(r) for r in live_raw_rows]
                for existing in live_rows:
                    if existing.get("data_source") == "futu_sync":
                        raise BrokerPolicyError(
                            f"broker {canonical_broker!r} contains futu_sync row {existing['record_id']}",
                            code="FUTU_MANAGED_HOLDING_READONLY",
                            status_code=409,
                        )
                live_digest = _compute_broker_set_digest(live_rows)
                live_hash = self._compute_batch_preview_hash(
                    account_id=account_id,
                    canonical_broker=canonical_broker,
                    snapshot_as_of=resolved_as_of,
                    zero_missing_in_broker=zero_missing_in_broker,
                    targets=normalized_targets,
                    broker_set_digest=live_digest,
                    manages_cash=live_manages_cash,
                )
                if live_hash != expected_hash:
                    raise ManualHoldingError(
                        "batch snapshot preview_hash is stale; broker holdings or custody state changed",
                        code="SNAPSHOT_PREVIEW_STALE",
                        status_code=409,
                        details={
                            "provided_preview_hash": expected_hash,
                            "current_preview_hash": live_hash,
                            "current_broker_set_digest": live_digest,
                        },
                    )

                live_diff = self._plan_batch_diff(
                    current_rows=live_rows,
                    targets=normalized_targets,
                    zero_missing_in_broker=zero_missing_in_broker,
                )
                live_cash_identities = [
                    (account_id, canonical_broker, item["asset_id"])
                    for item in live_diff["to_create"]
                ] + [
                    (account_id, canonical_broker, item["target"]["asset_id"])
                    for item in live_diff["to_update"]
                ] + [
                    (account_id, canonical_broker, item["asset_id"])
                    for item in live_diff["to_zero"]
                ]
                self._assert_no_applying_cash_effect(live_cash_identities)

                now_utc = utc_now_iso()
                now_legacy = format_holding_date(bj_now_naive())
                snapshot_id = f"msnp_{uuid.uuid4().hex[:16]}"
                created_rows: list[dict[str, Any]] = []
                updated_rows: list[dict[str, Any]] = []
                zeroed_rows: list[dict[str, Any]] = []

                for item in live_diff["to_create"]:
                    new_rid = f"hld_{uuid.uuid4().hex[:16]}"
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
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', NULL, ?, ?, ?, 1, ?, ?, ?, ?, NULL)
                        """,
                        (
                            new_rid,
                            account_id,
                            canonical_broker,
                            item["asset_id"],
                            item["asset_name"],
                            item["asset_type"],
                            item["quantity"],
                            item["avg_cost"],
                            item["contract_multiplier"],
                            item["currency"],
                            item["asset_class"],
                            item["industry"],
                            json.dumps(item["tag"], ensure_ascii=False, separators=(",", ":")),
                            now_utc,
                            resolved_as_of,
                            snapshot_id,
                            now_legacy,
                            now_legacy,
                            now_utc,
                            now_utc,
                        ),
                    )
                    sync_holding_source_timestamps(conn, new_rid, now_legacy, created=True)
                    after = _serialize_holding_row(
                        _row_to_decimal_dict(
                            conn.execute("SELECT * FROM holdings WHERE record_id = ?", (new_rid,)).fetchone()
                        )
                    )
                    created_rows.append(after)
                    record_audit_log_in_tx(
                        conn,
                        entity_type="holding",
                        record_id=new_rid,
                        account=account_id,
                        action="batch_snapshot_create",
                        actor=actor,
                        before=None,
                        after=after,
                        reason=reason or f"batch_snapshot:{snapshot_id}",
                        created_at_utc=now_utc,
                    )

                for upd in live_diff["to_update"]:
                    rid = upd["record_id"]
                    ver = int(upd["row_version"])
                    t = upd["target"]
                    cursor = conn.execute(
                        """
                        UPDATE holdings
                        SET asset_name = ?, asset_type = ?, quantity = ?, avg_cost = ?,
                            contract_multiplier = ?, currency = ?, asset_class = ?,
                            industry = ?, tag_json = ?, data_source = 'manual',
                            manual_snapshot_at_utc = ?, snapshot_as_of = ?,
                            source_snapshot_id = ?, legacy_updated_at = ?,
                            updated_at_utc = ?, row_version = row_version + 1
                        WHERE record_id = ? AND row_version = ?
                        """,
                        (
                            t["asset_name"],
                            t["asset_type"],
                            t["quantity"],
                            t["avg_cost"],
                            t["contract_multiplier"],
                            t["currency"],
                            t["asset_class"],
                            t["industry"],
                            json.dumps(t["tag"], ensure_ascii=False, separators=(",", ":")),
                            now_utc,
                            resolved_as_of,
                            snapshot_id,
                            now_legacy,
                            now_utc,
                            rid,
                            ver,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise ManualHoldingError(
                            f"concurrent holding mutation detected for {rid}",
                            code="SNAPSHOT_PREVIEW_STALE",
                            status_code=409,
                        )
                    sync_holding_source_timestamps(conn, rid, now_legacy, created=False)
                    after = _serialize_holding_row(
                        _row_to_decimal_dict(
                            conn.execute("SELECT * FROM holdings WHERE record_id = ?", (rid,)).fetchone()
                        )
                    )
                    updated_rows.append(after)
                    record_audit_log_in_tx(
                        conn,
                        entity_type="holding",
                        record_id=rid,
                        account=account_id,
                        action="batch_snapshot_update",
                        actor=actor,
                        before=upd["before"],
                        after=after,
                        reason=reason or f"batch_snapshot:{snapshot_id}",
                        created_at_utc=now_utc,
                    )

                for zero_item in live_diff["to_zero"]:
                    rid = zero_item["record_id"]
                    ver = int(zero_item["row_version"])
                    cursor = conn.execute(
                        """
                        UPDATE holdings
                        SET quantity = '0', data_source = 'manual',
                            manual_snapshot_at_utc = ?, snapshot_as_of = ?,
                            source_snapshot_id = ?, legacy_updated_at = ?,
                            updated_at_utc = ?, row_version = row_version + 1
                        WHERE record_id = ? AND row_version = ?
                        """,
                        (
                            now_utc,
                            resolved_as_of,
                            snapshot_id,
                            now_legacy,
                            now_utc,
                            rid,
                            ver,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise ManualHoldingError(
                            f"concurrent holding mutation detected while zeroing {rid}",
                            code="SNAPSHOT_PREVIEW_STALE",
                            status_code=409,
                        )
                    sync_holding_source_timestamps(conn, rid, now_legacy, created=False)
                    after = _serialize_holding_row(
                        _row_to_decimal_dict(
                            conn.execute("SELECT * FROM holdings WHERE record_id = ?", (rid,)).fetchone()
                        )
                    )
                    zeroed_rows.append(after)
                    record_audit_log_in_tx(
                        conn,
                        entity_type="holding",
                        record_id=rid,
                        account=account_id,
                        action="batch_snapshot_zero",
                        actor=actor,
                        before=zero_item["before"],
                        after=after,
                        reason=reason or f"batch_snapshot:{snapshot_id}",
                        created_at_utc=now_utc,
                    )

                conn.execute(
                    "UPDATE accounts SET manual_snapshot_at_utc = ?, updated_at_utc = ? WHERE account_id = ?",
                    (now_utc, now_utc, account_id),
                )
                write_seq = bump_write_seq(conn)

        return {
            "success": True,
            "dry_run": False,
            "applied": True,
            "account_id": account_id,
            "broker": canonical_broker,
            "snapshot_id": snapshot_id,
            "snapshot_as_of": resolved_as_of,
            "zero_missing_in_broker": bool(zero_missing_in_broker),
            "broker_set_digest": live_digest,
            "preview_hash": live_hash,
            "created_count": len(created_rows),
            "updated_count": len(updated_rows),
            "zeroed_count": len(zeroed_rows),
            "unchanged_count": len(live_diff["unchanged"]),
            "created": created_rows,
            "updated": updated_rows,
            "zeroed": zeroed_rows,
            "write_seq": write_seq,
        }


__all__ = [
    "ManualHoldingError",
    "ManualHoldingService",
    "NumericDomainError",
]
