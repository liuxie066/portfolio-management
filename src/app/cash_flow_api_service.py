"""Application service for external cash-flow creation, FX confirmation, discovery & recovery.

Implements v7 §4.3, §4.4, & §5.3:
- Step A: Single-transaction SQLite commit with wide-scope
  ``idx_cash_flow_manual_scope(account, flow_date, currency)`` Python
  ``ManualCashFlowFacts.validate()`` duplicate check (closing F06 & G02),
  exact ``client_request_id`` + ``request_digest`` idempotency.
- Step B: Foreign-currency FX confirmation under shared
  ``cash_flow_record_lock_key(record_id)`` with live main-DB re-read drift
  interception (``409 CASH_FLOW_ROW_DRIFTED``, zero op-DB writes, closing G03)
  and single-tx ``record_fx_confirmation_if_absent_or_matching`` (``409 FX_CONFIRMATION_CONFLICT``).
- Step C: Post-unlock targeted discovery via ``CashFlowEffectService.scan()``
  (returning ``202 pending_scan`` on transient scan failure).
- Unified ``preview -> confirm -> recover`` delegation without shortcut ``record-only``.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, date, datetime
from decimal import Decimal, ROUND_HALF_UP, localcontext
import hashlib
import json
import sqlite3
from typing import Any, Callable, Dict, Optional
import uuid

from src.app.cash_flow_effect_service import (
    CashFlowEffectConflictError,
    CashFlowEffectService,
)
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.cash_flow_fx_confirmation import ALLOWED_FX_EVIDENCE_TYPES
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.operation_state._fx_confirmation_mixin import FXConfirmationConflictError
from src.app.operation_state_store import OperationStateStore
from src.domain.broker_policy import (
    BrokerPolicyError,
    evaluate_cash_flow_broker_policy,
)
from src.domain.cash_flow_contracts import (
    CASH_FLOW_MONEY_QUANT,
    CompletedCashFlowFacts,
    ManualCashFlowFacts,
    RawCashFlowRecord,
    cash_flow_generated_fingerprint,
    normalize_cash_flow_rate_source,
)
from src.domain.holding_values import canonical_holding_number
from src.process_lock import (
    account_lock_key,
    cash_flow_record_lock_key,
    host_quiesce_shared,
    process_lock,
)
from src.storage.sqlite.connection import (
    NumericDomainError,
    canonical_decimal_text,
    parse_strict_decimal,
    utc_now_iso,
    validate_cash_amount,
)
from src.storage.sqlite.migrations import bump_write_seq
from src.storage.sqlite.repositories.accounts import record_audit_log_in_tx
from src.storage.sqlite.repositories.cash_flow import _row_to_raw_cash_flow_record


_SUPPORTED_CURRENCIES = frozenset({"CNY", "USD", "HKD"})


class CashFlowApiError(ValueError):
    """Structured error for cash-flow API operations."""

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


def _sha256_canonical(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_strict_date(value: Any, *, field_name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if len(text) != 10:
        raise CashFlowApiError(
            f"{field_name} must be YYYY-MM-DD, got {value!r}",
            code="INVALID_CASH_FLOW_PAYLOAD",
            status_code=422,
            details={"field": field_name},
        )
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise CashFlowApiError(
            f"{field_name} is not a valid date: {value!r}",
            code="INVALID_CASH_FLOW_PAYLOAD",
            status_code=422,
            details={"field": field_name},
        ) from exc


def _parse_positive_rate(value: Any) -> Decimal:
    try:
        rate = parse_strict_decimal(value, field_name="exchange_rate")
    except NumericDomainError as exc:
        raise CashFlowApiError(
            str(exc),
            code="INVALID_FX_EVIDENCE",
            status_code=422,
            details={"field": "exchange_rate"},
        ) from exc
    if rate <= 0:
        raise CashFlowApiError(
            "exchange_rate must be positive",
            code="INVALID_FX_EVIDENCE",
            status_code=422,
            details={"field": "exchange_rate"},
        )
    return rate


def _compute_cny_amount_80(amount: Decimal, rate: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 80
        cny = (amount * rate).quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP)
    return validate_cash_amount(cny, field_name="cny_amount")


def _facts_tuple(facts: CompletedCashFlowFacts) -> tuple[Any, ...]:
    return (
        facts.account,
        facts.broker,
        facts.flow_date.isoformat(),
        facts.amount.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP),
        facts.currency,
        facts.flow_type,
        facts.exchange_rate,
        facts.cny_amount.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP),
        facts.dedup_key,
    )


class CashFlowApiService:
    """Application boundary for Lynx / service external cash-flow operations."""

    def __init__(
        self,
        *,
        storage: Any,
        operation_store: Optional[OperationStateStore] = None,
        effect_store: Optional[CashFlowEffectStore] = None,
        effect_service: Optional[CashFlowEffectService] = None,
        evidence_store: Optional[FutuSyncEvidenceStore] = None,
        after_step_a_hook: Optional[Callable[[str, bool], None]] = None,
    ) -> None:
        self.storage = storage
        self._operation_store = operation_store
        self._effect_store = effect_store
        self._effect_service = effect_service
        self.evidence_store = evidence_store or FutuSyncEvidenceStore()
        self._after_step_a_hook = after_step_a_hook

    def _require_sqlite_storage(self) -> None:
        if (
            getattr(self.storage, "backend_name", None) != "sqlite"
            or not hasattr(self.storage, "cash_flow")
            or not hasattr(self.storage, "accounts")
        ):
            raise CashFlowApiError(
                "cash-flow API writes require the SQLite primary storage backend",
                code="UNSUPPORTED_STORAGE_BACKEND",
                status_code=501,
                details={"backend": getattr(self.storage, "backend_name", None)},
            )

    def _quiesce_data_dir(self):
        return self.storage.connection_manager.quiesce_data_dir

    def _get_operation_store(self) -> OperationStateStore:
        if self._operation_store is None:
            self._operation_store = OperationStateStore(data_dir=self._quiesce_data_dir())
        return self._operation_store

    def _get_effect_store(self) -> CashFlowEffectStore:
        if self._effect_store is None:
            self._effect_store = CashFlowEffectStore()
        return self._effect_store

    def _get_effect_service(self) -> CashFlowEffectService:
        if self._effect_service is None:
            self._effect_service = CashFlowEffectService(
                storage=self.storage,
                store=self._get_effect_store(),
            )
        return self._effect_service

    def _get_readonly_effect_service(self) -> CashFlowEffectService:
        if self._effect_service is not None:
            return self._effect_service
        store = (
            self._effect_store
            if self._effect_store is not None
            else CashFlowEffectStore(read_only=True)
        )
        return CashFlowEffectService(storage=self.storage, store=store)

    def _account_brokers_in_conn(self, conn: sqlite3.Connection, account_id: str) -> list[str]:
        h_rows = conn.execute(
            "SELECT DISTINCT broker FROM holdings WHERE account = ?",
            (account_id,),
        ).fetchall()
        cf_rows = conn.execute(
            "SELECT DISTINCT broker FROM cash_flow WHERE account = ?",
            (account_id,),
        ).fetchall()
        brokers: set[str] = set()
        for r in h_rows:
            if r["broker"] and str(r["broker"]).strip():
                # Preserve exact physical holdings broker string so whitespace collisions are caught.
                brokers.add(str(r["broker"]))
        for r in cf_rows:
            if r["broker"] and str(r["broker"]).strip():
                # Strip historical cash_flow brokers so Step A dedup handles whitespace pending rows.
                brokers.add(str(r["broker"]).strip())
        store = self._effect_store
        if store is None:
            db_path = CashFlowEffectStore.resolve_db_path()
            if db_path.exists():
                store = CashFlowEffectStore(db_path=db_path, read_only=True)
        if store is not None:
            from src.app.manual_holding_service import _extract_effect_brokers_for_account

            brokers.update(_extract_effect_brokers_for_account(store, account_id))
        return sorted(brokers)

    def _account_brokers(self, account_id: str) -> list[str]:
        with self.storage.connection_manager.read_connection() as conn:
            return self._account_brokers_in_conn(conn, account_id)

    def _require_active_account(self, account_id: str) -> dict[str, Any]:
        cleaned = str(account_id or "").strip()
        if not cleaned or cleaned != str(account_id):
            raise CashFlowApiError(
                f"account must be a trimmed non-empty slug: {account_id!r}",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
                details={"field": "account"},
            )
        row = self.storage.accounts.get_account(cleaned)
        if row is None:
            raise CashFlowApiError(
                f"account not found: {cleaned}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
                details={"account": cleaned},
            )
        if row["status"] == "archived":
            raise CashFlowApiError(
                f"archived account cannot accept cash-flow writes: {cleaned}",
                code="ACCOUNT_ARCHIVED",
                status_code=409,
                details={"account": cleaned},
            )
        return row

    def _prepare_create_request(
        self,
        *,
        account: str,
        broker: str,
        flow_date: str | date,
        amount: Decimal | str | int,
        currency: str,
        remark: Optional[str],
        exchange_rate: Optional[Decimal | str | int],
        rate_date: Optional[str | date],
        rate_source: Optional[str],
        exchange_rate_evidence_type: Optional[str],
    ) -> dict[str, Any]:
        self._require_active_account(account)
        parsed_date = _parse_strict_date(flow_date, field_name="flow_date")
        resolved_currency = str(currency or "").strip().upper()
        if resolved_currency not in _SUPPORTED_CURRENCIES:
            raise CashFlowApiError(
                f"unsupported currency: {currency!r}; expected one of {sorted(_SUPPORTED_CURRENCIES)}",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
                details={"field": "currency"},
            )
        amount_dec = validate_cash_amount(amount, field_name="amount")
        if amount_dec == 0:
            raise CashFlowApiError(
                "cash_flow amount must be nonzero",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
                details={"field": "amount"},
            )
        amount_q = amount_dec.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP)
        if amount_q == 0:
            raise CashFlowApiError(
                "cash_flow amount must remain nonzero at 0.01 precision",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
                details={"field": "amount"},
            )

        manages_cash = bool(self.evidence_store.manages_cash(account))
        existing_brokers = self._account_brokers(account)
        broker_decision = evaluate_cash_flow_broker_policy(
            raw_broker=broker,
            manages_cash=manages_cash,
            existing_brokers=existing_brokers,
        )
        canonical_broker = broker_decision.canonical_broker
        cleaned_remark = str(remark).strip() if remark is not None and str(remark).strip() else None

        fx_evidence: Optional[dict[str, str]] = None
        if resolved_currency == "CNY":
            if exchange_rate not in (None, ""):
                provided_rate = _parse_positive_rate(exchange_rate)
                if provided_rate != Decimal("1"):
                    raise CashFlowApiError(
                        "CNY cash_flow must have exchange_rate=1",
                        code="INVALID_FX_EVIDENCE",
                        status_code=422,
                    )
            resolved_rate = Decimal("1")
            resolved_cny = amount_q
        else:
            if exchange_rate in (None, "") or rate_date in (None, "") or not rate_source or not exchange_rate_evidence_type:
                raise CashFlowApiError(
                    "foreign-currency cash_flow requires exchange_rate, rate_date, "
                    "rate_source, and exchange_rate_evidence_type",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                )
            resolved_rate = _parse_positive_rate(exchange_rate)
            parsed_rate_date = _parse_strict_date(rate_date, field_name="rate_date")
            if parsed_rate_date != parsed_date:
                raise CashFlowApiError(
                    f"rate_date ({parsed_rate_date.isoformat()}) must equal flow_date ({parsed_date.isoformat()})",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                    details={
                        "rate_date": parsed_rate_date.isoformat(),
                        "flow_date": parsed_date.isoformat(),
                    },
                )
            try:
                normalized_source = normalize_cash_flow_rate_source(rate_source)
            except ValueError as exc:
                raise CashFlowApiError(
                    str(exc),
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                    details={"field": "rate_source"},
                ) from exc
            resolved_ev_type = str(exchange_rate_evidence_type).strip()
            if resolved_ev_type not in ALLOWED_FX_EVIDENCE_TYPES:
                raise CashFlowApiError(
                    f"exchange_rate_evidence_type must be one of {sorted(ALLOWED_FX_EVIDENCE_TYPES)}",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                    details={"field": "exchange_rate_evidence_type"},
                )
            resolved_cny = _compute_cny_amount_80(amount_q, resolved_rate)
            fx_evidence = {
                "exchange_rate_date": parsed_rate_date.isoformat(),
                "exchange_rate_source": normalized_source,
                "exchange_rate_evidence_type": resolved_ev_type,
            }

        manual_raw = RawCashFlowRecord(
            record_id="",
            raw_fields={
                "flow_date": parsed_date,
                "account": account,
                "broker": canonical_broker,
                "amount": amount_q,
                "currency": resolved_currency,
                "remark": cleaned_remark,
            },
            source="application-write",
        )
        manual_facts = ManualCashFlowFacts.require(manual_raw)
        expected_flow_type = manual_facts.expected_flow_type
        expected_dedup_key = manual_facts.expected_dedup_key

        completed_facts = CompletedCashFlowFacts.require(
            RawCashFlowRecord(
                record_id="",
                raw_fields={
                    "flow_date": parsed_date,
                    "account": account,
                    "broker": canonical_broker,
                    "amount": amount_q,
                    "currency": resolved_currency,
                    "flow_type": expected_flow_type,
                    "exchange_rate": resolved_rate,
                    "cny_amount": resolved_cny,
                    "dedup_key": expected_dedup_key,
                    "source": "manual",
                    "remark": cleaned_remark,
                },
                source="application-write",
            )
        )
        request_fingerprint = cash_flow_generated_fingerprint(completed_facts)
        request_digest = _sha256_canonical({
            "contract": "pm.cash_flow_create_request.v1",
            "account": account,
            "broker": canonical_broker,
            "flow_date": parsed_date.isoformat(),
            "amount": canonical_holding_number(amount_q),
            "currency": resolved_currency,
            "flow_type": expected_flow_type,
            "exchange_rate": canonical_holding_number(resolved_rate),
            "cny_amount": canonical_holding_number(resolved_cny),
            "dedup_key": expected_dedup_key,
            "remark": cleaned_remark,
            "fx_evidence": fx_evidence,
        })
        return {
            "account": account,
            "canonical_broker": canonical_broker,
            "managed_futu": broker_decision.managed_futu,
            "flow_date": parsed_date,
            "amount": amount_q,
            "currency": resolved_currency,
            "flow_type": expected_flow_type,
            "exchange_rate": resolved_rate,
            "cny_amount": resolved_cny,
            "expected_dedup_key": expected_dedup_key,
            "remark": cleaned_remark,
            "fx_evidence": fx_evidence,
            "completed_facts": completed_facts,
            "request_fingerprint": request_fingerprint,
            "request_digest": request_digest,
        }

    @staticmethod
    def _inspect_step_a_candidates(
        conn: sqlite3.Connection,
        *,
        account: str,
        flow_date_iso: str,
        currency: str,
        expected_dedup_key: str,
        client_request_id: Optional[str],
    ) -> tuple[Optional[sqlite3.Row], list[sqlite3.Row]]:
        """Query client_request_id, dedup_key, and wide manual scope (no SQL broker filter!)."""
        by_req_id = (
            conn.execute(
                "SELECT * FROM cash_flow WHERE client_request_id = ?",
                (client_request_id,),
            ).fetchone()
            if client_request_id
            else None
        )
        by_dedup = conn.execute(
            "SELECT * FROM cash_flow WHERE dedup_key = ?",
            (expected_dedup_key,),
        ).fetchall()
        # Wide scope via idx_cash_flow_manual_scope(account, flow_date, currency).
        # Never filter by raw broker in SQL so leading/trailing ASCII/full-width spaces
        # or tabs on historical pending rows are normalized in Python by ManualCashFlowFacts.
        scope_rows = conn.execute(
            """
            SELECT * FROM cash_flow
            WHERE account = ? AND flow_date = ? AND currency = ?
            ORDER BY record_id ASC
            """,
            (account, flow_date_iso, currency),
        ).fetchall()

        fetched_at = datetime.now(UTC)
        matched_by_rid: dict[str, sqlite3.Row] = {}
        for row in (*by_dedup, *scope_rows):
            rid = str(row["record_id"])
            if rid in matched_by_rid:
                continue
            stored_key = row["dedup_key"]
            if stored_key == expected_dedup_key:
                matched_by_rid[rid] = row
                continue
            raw_rec = _row_to_raw_cash_flow_record(row, fetched_at=fetched_at)
            manual, _issues = ManualCashFlowFacts.validate(raw_rec)
            if manual is not None and manual.expected_dedup_key == expected_dedup_key:
                matched_by_rid[rid] = row
        matched_rows = [matched_by_rid[rid] for rid in sorted(matched_by_rid)]
        return by_req_id, matched_rows

    @staticmethod
    def _evaluate_step_a_conflict(
        *,
        by_req_id: Optional[sqlite3.Row],
        matched_rows: list[sqlite3.Row],
        expected_dedup_key: str,
        request_digest: str,
        client_request_id: Optional[str],
    ) -> Optional[str]:
        """Return existing record_id on valid idempotent replay, None on fresh insert, or raise 409."""
        if by_req_id is not None:
            req_rid = str(by_req_id["record_id"])
            for row in matched_rows:
                if str(row["record_id"]) != req_rid:
                    raise CashFlowApiError(
                        f"client_request_id={client_request_id!r} (record_id={req_rid}) conflicts "
                        f"with another cash_flow row (record_id={row['record_id']}) sharing the same business key",
                        code="CASH_FLOW_IDENTITY_CONFLICT",
                        status_code=409,
                        details={
                            "client_request_id": client_request_id,
                            "request_record_id": req_rid,
                            "conflicting_record_id": str(row["record_id"]),
                        },
                    )
            if str(by_req_id["request_digest"] or "") != request_digest:
                raise CashFlowApiError(
                    f"client_request_id={client_request_id!r} was already used with different request payload",
                    code="CASH_FLOW_REQUEST_ID_CONFLICT",
                    status_code=409,
                    details={
                        "client_request_id": client_request_id,
                        "record_id": req_rid,
                    },
                )
            return req_rid

        if matched_rows:
            hit = matched_rows[0]
            hit_rid = str(hit["record_id"])
            stored_key = hit["dedup_key"]
            if stored_key is None or not str(stored_key).strip():
                raise CashFlowApiError(
                    f"a pending cash_flow row ({hit_rid}) already exists with the same canonical identity; "
                    "reconcile the pending row instead of creating a duplicate",
                    code="CASH_FLOW_PENDING_DUPLICATE",
                    status_code=409,
                    details={"record_id": hit_rid, "expected_dedup_key": expected_dedup_key},
                )
            if str(stored_key) != expected_dedup_key:
                raise CashFlowApiError(
                    f"an existing cash_flow row ({hit_rid}) matches the canonical identity with a stale dedup_key; "
                    "reconcile it first",
                    code="CASH_FLOW_STALE_DEDUP_CONFLICT",
                    status_code=409,
                    details={
                        "record_id": hit_rid,
                        "stored_dedup_key": str(stored_key),
                        "expected_dedup_key": expected_dedup_key,
                    },
                )
            raise CashFlowApiError(
                f"duplicate cash_flow already exists (record_id={hit_rid})",
                code="CASH_FLOW_DEDUP_CONFLICT",
                status_code=409,
                details={"record_id": hit_rid, "dedup_key": expected_dedup_key},
            )
        return None

    def create_cash_flow(
        self,
        *,
        account: str,
        broker: str,
        flow_date: str | date,
        amount: Decimal | str | int,
        currency: str,
        remark: Optional[str] = None,
        exchange_rate: Optional[Decimal | str | int] = None,
        rate_date: Optional[str | date] = None,
        rate_source: Optional[str] = None,
        exchange_rate_evidence_type: Optional[str] = None,
        client_request_id: Optional[str] = None,
        dry_run: bool = True,
        confirm: bool = False,
        actor: str = "lynx_api",
    ) -> Dict[str, Any]:
        """Create an external cash flow with Step A/B/C atomicity, drift checks & discovery."""
        self._require_sqlite_storage()
        if not dry_run:
            if not confirm:
                raise CashFlowApiError(
                    "creating a cash flow with dry_run=False requires explicit confirm=True",
                    code="CONFIRMATION_REQUIRED",
                    status_code=400,
                )
            if not client_request_id or not str(client_request_id).strip():
                raise CashFlowApiError(
                    "creating a cash flow with dry_run=False requires client_request_id",
                    code="CLIENT_REQUEST_ID_REQUIRED",
                    status_code=422,
                )

        prepared = self._prepare_create_request(
            account=account,
            broker=broker,
            flow_date=flow_date,
            amount=amount,
            currency=currency,
            remark=remark,
            exchange_rate=exchange_rate,
            rate_date=rate_date,
            rate_source=rate_source,
            exchange_rate_evidence_type=exchange_rate_evidence_type,
        )
        cleaned_req_id = str(client_request_id).strip() if client_request_id else None

        # Strict zero-write preview (including dry_run=True, confirm=True!)
        if dry_run:
            with self.storage.connection_manager.read_connection() as conn:
                by_req_id, matched_rows = self._inspect_step_a_candidates(
                    conn,
                    account=prepared["account"],
                    flow_date_iso=prepared["flow_date"].isoformat(),
                    currency=prepared["currency"],
                    expected_dedup_key=prepared["expected_dedup_key"],
                    client_request_id=cleaned_req_id,
                )
            replayed_rid = self._evaluate_step_a_conflict(
                by_req_id=by_req_id,
                matched_rows=matched_rows,
                expected_dedup_key=prepared["expected_dedup_key"],
                request_digest=prepared["request_digest"],
                client_request_id=cleaned_req_id,
            )
            return {
                "success": True,
                "status_code": 200,
                "dry_run": True,
                "applied": False,
                "replayed": replayed_rid is not None,
                "record_id": replayed_rid,
                "managed_futu": prepared["managed_futu"],
                "expected_dedup_key": prepared["expected_dedup_key"],
                "request_digest": prepared["request_digest"],
                "cash_flow": {
                    "account": prepared["account"],
                    "broker": prepared["canonical_broker"],
                    "flow_date": prepared["flow_date"].isoformat(),
                    "amount": canonical_holding_number(prepared["amount"]),
                    "currency": prepared["currency"],
                    "flow_type": prepared["flow_type"],
                    "exchange_rate": canonical_holding_number(prepared["exchange_rate"]),
                    "cny_amount": canonical_holding_number(prepared["cny_amount"]),
                    "dedup_key": prepared["expected_dedup_key"],
                    "remark": prepared["remark"],
                    "fx_evidence": prepared["fx_evidence"],
                },
            }

        # ========== Step A: Main DB single-tx commit ==========
        q_dir = self._quiesce_data_dir()
        replayed = False
        record_id = ""
        write_seq: Optional[int] = None
        with ExitStack() as stack:
            stack.enter_context(host_quiesce_shared(data_dir=q_dir))
            stack.enter_context(process_lock(account_lock_key(account), data_dir=q_dir))
            with self.storage.connection_manager.write_transaction() as conn:
                live_brokers = self._account_brokers_in_conn(conn, account)
                evaluate_cash_flow_broker_policy(
                    raw_broker=broker,
                    manages_cash=bool(self.evidence_store.manages_cash(account)),
                    existing_brokers=live_brokers,
                )
                by_req_id, matched_rows = self._inspect_step_a_candidates(
                    conn,
                    account=prepared["account"],
                    flow_date_iso=prepared["flow_date"].isoformat(),
                    currency=prepared["currency"],
                    expected_dedup_key=prepared["expected_dedup_key"],
                    client_request_id=cleaned_req_id,
                )
                existing_rid = self._evaluate_step_a_conflict(
                    by_req_id=by_req_id,
                    matched_rows=matched_rows,
                    expected_dedup_key=prepared["expected_dedup_key"],
                    request_digest=prepared["request_digest"],
                    client_request_id=cleaned_req_id,
                )
                if existing_rid is not None:
                    replayed = True
                    record_id = existing_rid
                else:
                    now_utc = utc_now_iso()
                    record_id = f"cf_{uuid.uuid4().hex[:16]}"
                    conn.execute(
                        """
                        INSERT INTO cash_flow(
                            record_id, flow_date, account, broker, amount, currency,
                            flow_type, exchange_rate, cny_amount, dedup_key, source,
                            remark, client_request_id, request_digest,
                            source_updated_at, created_at_utc, updated_at_utc, imported_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?, ?, ?, NULL, ?, ?, NULL)
                        """,
                        (
                            record_id,
                            prepared["flow_date"].isoformat(),
                            prepared["account"],
                            prepared["canonical_broker"],
                            canonical_decimal_text(prepared["amount"], field_name="amount"),
                            prepared["currency"],
                            prepared["flow_type"],
                            canonical_decimal_text(prepared["exchange_rate"], field_name="exchange_rate"),
                            canonical_decimal_text(prepared["cny_amount"], field_name="cny_amount"),
                            prepared["expected_dedup_key"],
                            prepared["remark"],
                            cleaned_req_id,
                            prepared["request_digest"],
                            now_utc,
                            now_utc,
                        ),
                    )
                    record_audit_log_in_tx(
                        conn,
                        entity_type="cash_flow",
                        record_id=record_id,
                        account=prepared["account"],
                        action="create",
                        actor=actor,
                        before=None,
                        after={
                            "record_id": record_id,
                            "account": prepared["account"],
                            "broker": prepared["canonical_broker"],
                            "flow_date": prepared["flow_date"].isoformat(),
                            "amount": canonical_holding_number(prepared["amount"]),
                            "currency": prepared["currency"],
                            "flow_type": prepared["flow_type"],
                            "exchange_rate": canonical_holding_number(prepared["exchange_rate"]),
                            "cny_amount": canonical_holding_number(prepared["cny_amount"]),
                            "dedup_key": prepared["expected_dedup_key"],
                            "client_request_id": cleaned_req_id,
                        },
                        reason="cash_flow_api_create",
                        created_at_utc=now_utc,
                    )
                    write_seq = bump_write_seq(conn)

        if callable(self._after_step_a_hook):
            self._after_step_a_hook(record_id, replayed)

        # ========== Step B: Foreign-currency FX confirmation under shared record lock ==========
        fx_confirmation_result: Optional[dict[str, Any]] = None
        if prepared["currency"] != "CNY":
            fx_ev = prepared["fx_evidence"]
            assert fx_ev is not None
            with host_quiesce_shared(data_dir=q_dir), process_lock(
                cash_flow_record_lock_key(record_id),
                data_dir=q_dir,
            ):
                live_records = self.storage.get_raw_cash_flows(record_id=record_id)
                if len(live_records) != 1:
                    raise CashFlowApiError(
                        f"cash_flow row {record_id} disappeared before Step B FX confirmation",
                        code="CASH_FLOW_ROW_DRIFTED",
                        status_code=409,
                        details={"record_id": record_id},
                    )
                live_facts, live_issues = CompletedCashFlowFacts.validate(live_records[0])
                if live_facts is None:
                    raise CashFlowApiError(
                        f"cash_flow row {record_id} became invalid before Step B FX confirmation",
                        code="CASH_FLOW_ROW_DRIFTED",
                        status_code=409,
                        details={
                            "record_id": record_id,
                            "issues": [i.as_dict() for i in live_issues],
                        },
                    )
                live_fp = cash_flow_generated_fingerprint(live_facts)
                if (
                    _facts_tuple(live_facts) != _facts_tuple(prepared["completed_facts"])
                    or live_fp != prepared["request_fingerprint"]
                ):
                    raise CashFlowApiError(
                        f"cash_flow row {record_id} drifted from request facts before FX confirmation; "
                        "use explicit fx-confirm after reviewing the live row",
                        code="CASH_FLOW_ROW_DRIFTED",
                        status_code=409,
                        details={
                            "record_id": record_id,
                            "expected_fingerprint": prepared["request_fingerprint"],
                            "live_fingerprint": live_fp,
                        },
                    )
                live_row_dict = {
                    "record_id": record_id,
                    "flow_date": live_facts.flow_date.isoformat(),
                    "exchange_rate": canonical_holding_number(live_facts.exchange_rate),
                    "cny_amount": canonical_holding_number(live_facts.cny_amount),
                    "generated_fingerprint": live_fp,
                }
                # Defer OperationStateStore initialization until after all drift checks pass
                # so a rejected Step B performs strictly zero writes (including DB creation).
                op_store = self._get_operation_store()
                try:
                    fx_confirmation_result = op_store.record_fx_confirmation_if_absent_or_matching(
                        confirmation_id=uuid.uuid4().hex,
                        record_id=record_id,
                        row=live_row_dict,
                        source_hash=live_fp,
                        exchange_rate=canonical_holding_number(live_facts.exchange_rate),
                        exchange_rate_date=fx_ev["exchange_rate_date"],
                        exchange_rate_source=fx_ev["exchange_rate_source"],
                        exchange_rate_evidence_type=fx_ev["exchange_rate_evidence_type"],
                        cny_amount=canonical_holding_number(live_facts.cny_amount),
                        confirmation={
                            **CashFlowEffectService._operator_context(),
                            "actor": actor,
                            "client_request_id": cleaned_req_id,
                        },
                    )
                except FXConfirmationConflictError as exc:
                    raise CashFlowApiError(
                        str(exc),
                        code="FX_CONFIRMATION_CONFLICT",
                        status_code=409,
                        details={"record_id": record_id},
                    ) from exc

        # ========== Step C: Post-unlock targeted discovery ==========
        effect: Optional[dict[str, Any]] = None
        discovery_status = "discovered"
        discovery_error: Optional[str] = None
        status_code = 200 if replayed else 201
        try:
            effect_svc = self._get_effect_service()
            effect_svc.scan()
            effect = effect_svc.store.get_latest_for_record(record_id, effect_kind="cash_flow")
            if effect is None:
                discovery_status = "pending_scan"
                status_code = 202
        except Exception as exc:
            discovery_status = "pending_scan"
            discovery_error = str(exc) or exc.__class__.__name__
            status_code = 202

        return {
            "success": True,
            "status_code": status_code,
            "dry_run": False,
            "applied": True,
            "replayed": replayed,
            "record_id": record_id,
            "managed_futu": prepared["managed_futu"],
            "expected_dedup_key": prepared["expected_dedup_key"],
            "request_digest": prepared["request_digest"],
            "fx_confirmation": fx_confirmation_result,
            "discovery_status": discovery_status,
            **({"discovery_error": discovery_error} if discovery_error else {}),
            "effect": effect,
            **({"write_seq": write_seq} if write_seq is not None else {}),
        }

    # ========== Explicit FX Confirmation (POST /cash-flows/{record_id}/fx-confirm) ==========

    def confirm_fx(
        self,
        record_id: str,
        *,
        exchange_rate: Decimal | str | int,
        rate_date: str | date,
        rate_source: str,
        exchange_rate_evidence_type: str = "manual_supplement",
        dry_run: bool = True,
        confirm: bool = False,
        actor: str = "lynx_api",
    ) -> Dict[str, Any]:
        """Explicit FX evidence confirmation sharing ``cash_flow_record_lock_key`` with Step B."""
        self._require_sqlite_storage()
        cleaned_rid = str(record_id or "").strip()
        if not cleaned_rid:
            raise CashFlowApiError(
                "record_id is required",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
            )
        if not dry_run and not confirm:
            raise CashFlowApiError(
                "fx-confirm with dry_run=False requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )

        resolved_rate = _parse_positive_rate(exchange_rate)
        parsed_rate_date = _parse_strict_date(rate_date, field_name="rate_date")
        try:
            normalized_source = normalize_cash_flow_rate_source(rate_source)
        except ValueError as exc:
            raise CashFlowApiError(
                str(exc),
                code="INVALID_FX_EVIDENCE",
                status_code=422,
            ) from exc
        resolved_ev_type = str(exchange_rate_evidence_type or "").strip()
        if resolved_ev_type not in ALLOWED_FX_EVIDENCE_TYPES:
            raise CashFlowApiError(
                f"exchange_rate_evidence_type must be one of {sorted(ALLOWED_FX_EVIDENCE_TYPES)}",
                code="INVALID_FX_EVIDENCE",
                status_code=422,
            )

        def _validate_live_row() -> tuple[RawCashFlowRecord, ManualCashFlowFacts, Optional[CompletedCashFlowFacts]]:
            rows = self.storage.get_raw_cash_flows(record_id=cleaned_rid)
            if not rows:
                raise CashFlowApiError(
                    f"cash_flow record not found: {cleaned_rid}",
                    code="CASH_FLOW_NOT_FOUND",
                    status_code=404,
                    details={"record_id": cleaned_rid},
                )
            raw = rows[0]
            manual, manual_issues = ManualCashFlowFacts.validate(raw)
            if manual is None:
                raise CashFlowApiError(
                    f"cash_flow row {cleaned_rid} failed manual validation",
                    code="INVALID_CASH_FLOW_ROW",
                    status_code=422,
                    details={"issues": [i.as_dict() for i in manual_issues]},
                )
            if manual.currency == "CNY":
                raise CashFlowApiError(
                    "CNY cash_flow does not accept foreign FX confirmation",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                )
            if parsed_rate_date != manual.flow_date:
                raise CashFlowApiError(
                    f"rate_date ({parsed_rate_date.isoformat()}) must equal flow_date ({manual.flow_date.isoformat()})",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                )
            completed, _ = CompletedCashFlowFacts.validate(raw, manual=manual)
            return raw, manual, completed

        if dry_run:
            _, manual, completed = _validate_live_row()
            expected_cny = _compute_cny_amount_80(manual.amount, resolved_rate)
            if completed is not None and (
                completed.exchange_rate != resolved_rate or completed.cny_amount != expected_cny
            ):
                raise CashFlowApiError(
                    f"cash_flow row {cleaned_rid} has live exchange_rate={completed.exchange_rate} "
                    f"which disagrees with requested {resolved_rate}",
                    code="CASH_FLOW_ROW_DRIFTED",
                    status_code=409,
                    details={
                        "record_id": cleaned_rid,
                        "live_exchange_rate": canonical_holding_number(completed.exchange_rate),
                        "requested_exchange_rate": canonical_holding_number(resolved_rate),
                    },
                )
            return {
                "success": True,
                "dry_run": True,
                "applied": False,
                "record_id": cleaned_rid,
                "needs_reconcile": completed is None,
                "exchange_rate": canonical_holding_number(resolved_rate),
                "cny_amount": canonical_holding_number(expected_cny),
                "exchange_rate_date": parsed_rate_date.isoformat(),
                "exchange_rate_source": normalized_source,
                "exchange_rate_evidence_type": resolved_ev_type,
            }

        q_dir = self._quiesce_data_dir()
        with host_quiesce_shared(data_dir=q_dir), process_lock(
            cash_flow_record_lock_key(cleaned_rid),
            data_dir=q_dir,
        ):
            _, manual, completed = _validate_live_row()
            expected_cny = _compute_cny_amount_80(manual.amount, resolved_rate)
            if completed is None:
                # Preflight existing FX confirmation before mutating primary storage.
                proposed_completed = CompletedCashFlowFacts(
                    manual=manual,
                    flow_type=manual.expected_flow_type,
                    exchange_rate=resolved_rate,
                    cny_amount=expected_cny,
                    dedup_key=manual.expected_dedup_key,
                    source="manual",
                )
                proposed_fp = cash_flow_generated_fingerprint(proposed_completed)
                proposed_row_dict = {
                    "record_id": cleaned_rid,
                    "flow_date": manual.flow_date.isoformat(),
                    "exchange_rate": canonical_holding_number(resolved_rate),
                    "cny_amount": canonical_holding_number(expected_cny),
                    "generated_fingerprint": proposed_fp,
                }
                preflight_store: Optional[OperationStateStore] = self._operation_store
                if preflight_store is None:
                    ro_path = OperationStateStore.resolve_db_path_read_only()
                    if ro_path.exists():
                        preflight_store = OperationStateStore(db_path=ro_path, read_only=True)
                if preflight_store is not None:
                    try:
                        preflight_store.check_fx_confirmation_compatible(
                            record_id=cleaned_rid,
                            row=proposed_row_dict,
                            source_hash=proposed_fp,
                            exchange_rate=canonical_holding_number(resolved_rate),
                            exchange_rate_date=parsed_rate_date.isoformat(),
                            exchange_rate_source=normalized_source,
                            exchange_rate_evidence_type=resolved_ev_type,
                            cny_amount=canonical_holding_number(expected_cny),
                        )
                    except FXConfirmationConflictError as exc:
                        raise CashFlowApiError(
                            str(exc),
                            code="FX_CONFIRMATION_CONFLICT",
                            status_code=409,
                            details={"record_id": cleaned_rid},
                        ) from exc
                # Reconcile pending row first with the confirmed manual rate.
                rec_res = self.storage.reconcile_cash_flows(
                    record_id=cleaned_rid,
                    dry_run=False,
                    manual_exchange_rate=resolved_rate,
                    rate_date=parsed_rate_date,
                    rate_source=normalized_source,
                )
                if not rec_res.get("success", True) or rec_res.get("error_count"):
                    raise CashFlowApiError(
                        f"failed to reconcile pending cash_flow {cleaned_rid} before FX confirmation",
                        code="CASH_FLOW_RECONCILE_FAILED",
                        status_code=409,
                        details={"reconcile": rec_res},
                    )
                _, manual, completed = _validate_live_row()
            if completed is None:
                raise CashFlowApiError(
                    f"cash_flow row {cleaned_rid} did not reach completed state",
                    code="CASH_FLOW_ROW_DRIFTED",
                    status_code=409,
                )
            if completed.exchange_rate != resolved_rate or completed.cny_amount != expected_cny:
                raise CashFlowApiError(
                    f"cash_flow row {cleaned_rid} has live exchange_rate={completed.exchange_rate} "
                    f"which disagrees with requested {resolved_rate}",
                    code="CASH_FLOW_ROW_DRIFTED",
                    status_code=409,
                    details={
                        "record_id": cleaned_rid,
                        "live_exchange_rate": canonical_holding_number(completed.exchange_rate),
                        "requested_exchange_rate": canonical_holding_number(resolved_rate),
                    },
                )
            live_fp = cash_flow_generated_fingerprint(completed)
            live_row_dict = {
                "record_id": cleaned_rid,
                "flow_date": completed.flow_date.isoformat(),
                "exchange_rate": canonical_holding_number(completed.exchange_rate),
                "cny_amount": canonical_holding_number(completed.cny_amount),
                "generated_fingerprint": live_fp,
            }
            op_store = self._get_operation_store()
            try:
                fx_res = op_store.record_fx_confirmation_if_absent_or_matching(
                    confirmation_id=uuid.uuid4().hex,
                    record_id=cleaned_rid,
                    row=live_row_dict,
                    source_hash=live_fp,
                    exchange_rate=canonical_holding_number(completed.exchange_rate),
                    exchange_rate_date=parsed_rate_date.isoformat(),
                    exchange_rate_source=normalized_source,
                    exchange_rate_evidence_type=resolved_ev_type,
                    cny_amount=canonical_holding_number(completed.cny_amount),
                    confirmation={
                        **CashFlowEffectService._operator_context(),
                        "actor": actor,
                    },
                )
            except FXConfirmationConflictError as exc:
                raise CashFlowApiError(
                    str(exc),
                    code="FX_CONFIRMATION_CONFLICT",
                    status_code=409,
                    details={"record_id": cleaned_rid},
                ) from exc

        return {
            "success": True,
            "dry_run": False,
            "applied": True,
            "record_id": cleaned_rid,
            "fx_confirmation": fx_res,
            "exchange_rate": canonical_holding_number(completed.exchange_rate),
            "cny_amount": canonical_holding_number(completed.cny_amount),
            "exchange_rate_date": parsed_rate_date.isoformat(),
            "exchange_rate_source": normalized_source,
            "exchange_rate_evidence_type": resolved_ev_type,
        }

    # ========== Minimal Technical Write: Discover ==========

    def discover_cash_flow(self, record_id: str) -> Dict[str, Any]:
        """Minimal technical write: scan cash_flow_effects.sqlite3 only; zero main-DB writes."""
        self._require_sqlite_storage()
        cleaned_rid = str(record_id or "").strip()
        if not cleaned_rid:
            raise CashFlowApiError(
                "record_id is required",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
            )
        rows = self.storage.get_raw_cash_flows(record_id=cleaned_rid)
        if not rows:
            raise CashFlowApiError(
                f"cash_flow record not found: {cleaned_rid}",
                code="CASH_FLOW_NOT_FOUND",
                status_code=404,
            )
        effect_svc = self._get_effect_service()
        scan_result = effect_svc.scan()
        effect = effect_svc.store.get_latest_for_record(cleaned_rid, effect_kind="cash_flow")
        return {
            "success": True,
            "record_id": cleaned_rid,
            "discovery_status": "discovered" if effect is not None else "not_found_after_scan",
            "effect": effect,
            "scan": {
                "scan_run_id": (scan_result.get("scan_run") or {}).get("scan_run_id"),
                "added": scan_result.get("added", 0),
                "changed": scan_result.get("changed", 0),
                "deleted": scan_result.get("deleted", 0),
                "blocked": scan_result.get("blocked", 0),
            },
        }

    # ========== Read & Unified Preview / Confirm / Recover Delegation ==========

    def list_cash_flows(self, *, account: Optional[str] = None) -> Dict[str, Any]:
        raw_records = self.storage.get_raw_cash_flows(account=account)
        effect_by_record: dict[str, dict[str, Any]] = {}
        try:
            store = self._effect_store
            if store is None:
                db_path = CashFlowEffectStore.resolve_db_path()
                if db_path.exists():
                    store = CashFlowEffectStore(db_path=db_path, read_only=True)
            if store is not None:
                for eff in store.list_effects(account=account, latest_only=True):
                    if eff.get("effect_kind") == "cash_flow":
                        effect_by_record[str(eff["record_id"])] = eff
        except Exception:
            pass

        items: list[dict[str, Any]] = []
        for raw in raw_records:
            fields = raw.canonical_fields()
            eff = effect_by_record.get(raw.record_id)
            items.append({
                "record_id": raw.record_id,
                **fields,
                "latest_effect": (
                    {
                        "effect_id": eff["effect_id"],
                        "version": eff["version"],
                        "state": eff["state"],
                        "mode": eff["mode"],
                        "last_error": eff.get("last_error"),
                    }
                    if eff is not None
                    else None
                ),
            })
        items.sort(key=lambda item: (str(item.get("flow_date") or ""), str(item.get("record_id") or "")), reverse=True)
        return {
            "success": True,
            "account": account,
            "cash_flows": items,
            "count": len(items),
        }

    def list_effects(
        self,
        *,
        account: Optional[str] = None,
        latest_only: bool = True,
        states: Optional[set[str]] = None,
    ) -> Dict[str, Any]:
        effect_svc = self._get_readonly_effect_service()
        effects = effect_svc.list_effects(
            account=account,
            latest_only=latest_only,
            states=states,
        )
        return {
            "success": True,
            "account": account,
            "effects": effects,
            "count": len(effects),
        }

    def preview_effect(
        self,
        effect_id: str,
        *,
        external_action: Optional[str] = None,
        historical_apply: bool = False,
        futu_posting: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        effect_svc = self._get_effect_service()
        return effect_svc.preview(
            effect_id,
            external_action=external_action,
            historical_apply=historical_apply,
            futu_posting=futu_posting,
            require_explicit_manual_action=True,
        )

    def confirm_effect(
        self,
        effect_id: str,
        *,
        preview_hash: str,
        confirm: bool = False,
        external_action: Optional[str] = None,
        historical_apply: bool = False,
        run_id: Optional[str] = None,
        futu_posting: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        if not confirm:
            raise CashFlowApiError(
                "confirming a cash-flow effect requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )
        if not preview_hash or not str(preview_hash).strip():
            raise CashFlowApiError(
                "confirming a cash-flow effect requires preview_hash",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )
        effect_svc = self._get_effect_service()
        return effect_svc.confirm(
            effect_id,
            preview_hash=str(preview_hash).strip(),
            confirm=True,
            external_action=external_action,
            historical_apply=historical_apply,
            run_id=run_id,
            futu_posting=futu_posting,
            require_explicit_manual_action=True,
        )

    def recover_effect(
        self,
        effect_id: str,
        *,
        dry_run: bool = True,
        confirm: bool = False,
    ) -> Dict[str, Any]:
        if not dry_run and not confirm:
            raise CashFlowApiError(
                "recovering an applying effect with dry_run=False requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )
        effect_svc = (
            self._get_readonly_effect_service()
            if dry_run
            else self._get_effect_service()
        )
        return effect_svc.recover(
            effect_id,
            dry_run=dry_run,
            confirm=confirm,
        )


__all__ = [
    "BrokerPolicyError",
    "CashFlowApiError",
    "CashFlowApiService",
    "CashFlowEffectConflictError",
    "NumericDomainError",
]
