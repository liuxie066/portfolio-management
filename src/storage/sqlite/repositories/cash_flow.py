"""SQLite repository for cash_flow with pure Decimal math and wide manual-scope indexing."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import hashlib
import json
import logging
import sqlite3
from typing import Any, Dict, List, Optional
import uuid

from src.domain.cash_flow_contracts import (
    CASH_FLOW_MONEY_QUANT,
    CashFlowManualDatasetAudit,
    CompletedCashFlowFacts,
    ManualCashFlowFacts,
    RawCashFlowRecord,
    cash_flow_generated_fingerprint,
    normalize_cash_flow_rate_source,
)
from src.models import CashFlow
from src.process_lock import process_lock

from ..connection import (
    _table_has_column,
    encode_source_timestamp,
    decode_source_timestamp,
    NumericDomainError,
    SqliteConnectionManager,
    canonical_decimal_text,
    utc_now_iso,
    validate_cash_amount,
)
from ..migrations import bump_write_seq
from .accounts import ensure_account_in_tx


_BEIJING_TZ = timezone(timedelta(hours=8))
_PENDING_IMPORT_RAW_META_KEY = "feishu_import_pending_cash_flow_raw_sources"


def pending_cash_flow_row_fingerprint(row_values: Dict[str, Any]) -> str:
    """Stable SHA-256 over normalized SQLite cash_flow business columns."""
    canonical = {
        "record_id": row_values.get("record_id"),
        "flow_date": row_values.get("flow_date"),
        "account": row_values.get("account"),
        "broker": row_values.get("broker"),
        "amount": row_values.get("amount"),
        "currency": row_values.get("currency"),
        "flow_type": row_values.get("flow_type"),
        "exchange_rate": row_values.get("exchange_rate"),
        "cny_amount": row_values.get("cny_amount"),
        "dedup_key": row_values.get("dedup_key"),
        "source": row_values.get("source"),
        "remark": row_values.get("remark"),
        "source_updated_at": row_values.get("source_updated_at"),
    }
    if row_values.get("source_updated_at_raw_json") is not None:
        canonical["source_updated_at_raw_json"] = row_values["source_updated_at_raw_json"]
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _is_incomplete_cash_flow_row(row: sqlite3.Row) -> bool:
    return any(
        row[col] is None
        for col in ("flow_type", "exchange_rate", "cny_amount", "dedup_key", "source")
    )


def _load_pending_import_raw_sources(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    meta_row = conn.execute(
        "SELECT value FROM db_meta WHERE key = ?",
        (_PENDING_IMPORT_RAW_META_KEY,),
    ).fetchone()
    if meta_row is None or not meta_row["value"]:
        return {}
    try:
        parsed = json.loads(str(meta_row["value"]))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _row_to_raw_cash_flow_record(
    row: sqlite3.Row,
    *,
    fetched_at: datetime,
    pending_raw_sources: Optional[Dict[str, Dict[str, Any]]] = None,
) -> RawCashFlowRecord:
    record_id = str(row["record_id"])
    if pending_raw_sources and _is_incomplete_cash_flow_row(row):
        entry = pending_raw_sources.get(record_id)
        if isinstance(entry, dict) and isinstance(entry.get("raw_fields"), dict):
            current_fp = pending_cash_flow_row_fingerprint({
                "record_id": record_id,
                "flow_date": row["flow_date"],
                "account": row["account"],
                "broker": row["broker"],
                "amount": row["amount"],
                "currency": row["currency"],
                "flow_type": row["flow_type"],
                "exchange_rate": row["exchange_rate"],
                "cny_amount": row["cny_amount"],
                "dedup_key": row["dedup_key"],
                "source": row["source"],
                "remark": row["remark"],
                "source_updated_at": row["source_updated_at"],
                "source_updated_at_raw_json": row["source_updated_at_raw_json"] if "source_updated_at_raw_json" in row.keys() else None,
            })
            if entry.get("row_fingerprint") == current_fp:
                return RawCashFlowRecord(
                    record_id=record_id,
                    raw_fields=dict(entry["raw_fields"]),
                    source="sqlite",
                    fetched_at=fetched_at,
                )
    return RawCashFlowRecord(
        record_id=record_id,
        raw_fields={
            "flow_date": row["flow_date"],
            "account": row["account"],
            "broker": row["broker"],
            "amount": row["amount"],
            "currency": row["currency"],
            "flow_type": row["flow_type"],
            "cny_amount": row["cny_amount"],
            "dedup_key": row["dedup_key"],
            "exchange_rate": row["exchange_rate"],
            "source": row["source"],
            "remark": row["remark"],
            "updated_at": decode_source_timestamp(row, raw_col="source_updated_at_raw_json", text_col="source_updated_at"),
        },
        source="sqlite",
        fetched_at=fetched_at,
    )


def _dict_to_cash_flow(data: Dict[str, Any]) -> CashFlow:
    flow_date = data.get("flow_date")
    if isinstance(flow_date, datetime):
        flow_date = (
            flow_date.astimezone(_BEIJING_TZ).date() if flow_date.tzinfo else flow_date.date()
        )
    elif isinstance(flow_date, (int, float)) and not isinstance(flow_date, bool):
        flow_date = datetime.fromtimestamp(float(flow_date) / 1000.0, tz=_BEIJING_TZ).date()
    elif isinstance(flow_date, str):
        candidate = flow_date.strip()
        if candidate:
            try:
                flow_date = date.fromisoformat(candidate)
            except ValueError:
                parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
                flow_date = (
                    parsed.astimezone(_BEIJING_TZ).date() if parsed.tzinfo else parsed.date()
                )
        else:
            flow_date = None

    def _opt_float(value: Any) -> Optional[float]:
        if value in (None, ""):
            return None
        return float(Decimal(str(value).strip()))

    return CashFlow(
        record_id=data.get("record_id"),
        flow_date=flow_date,
        account=data.get("account"),
        broker=data.get("broker"),
        amount=_opt_float(data.get("amount")),
        currency=data.get("currency"),
        cny_amount=_opt_float(data.get("cny_amount")),
        exchange_rate=_opt_float(data.get("exchange_rate")),
        flow_type=(
            data["flow_type"].strip().upper()
            if isinstance(data.get("flow_type"), str)
            else data.get("flow_type")
        ),
        dedup_key=data.get("dedup_key"),
        source=data.get("source"),
        remark=data.get("remark"),
        updated_at=data.get("updated_at"),
    )


class SqliteCashFlowRepository:
    """SQLite cash_flow repository matching PortfolioStorageProtocol."""

    def __init__(self, conn_manager: SqliteConnectionManager) -> None:
        self._conn_manager = conn_manager

    def _raw_cash_flows_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        account: Optional[str] = None,
        record_id: Optional[str] = None,
        fetched_at: Optional[datetime] = None,
    ) -> List[RawCashFlowRecord]:
        ts = fetched_at or datetime.now(UTC)
        if record_id is not None:
            rows = conn.execute(
                "SELECT * FROM cash_flow WHERE record_id = ?",
                (record_id,),
            ).fetchall()
        elif account is not None:
            rows = conn.execute(
                "SELECT * FROM cash_flow WHERE account = ? ORDER BY flow_date ASC, record_id ASC",
                (account,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM cash_flow ORDER BY flow_date ASC, record_id ASC"
            ).fetchall()
        pending_raw_sources = (
            _load_pending_import_raw_sources(conn)
            if any(_is_incomplete_cash_flow_row(row) for row in rows)
            else None
        )
        return [
            _row_to_raw_cash_flow_record(
                row,
                fetched_at=ts,
                pending_raw_sources=pending_raw_sources,
            )
            for row in rows
        ]

    def get_raw_cash_flows(
        self,
        *,
        account: Optional[str] = None,
        record_id: Optional[str] = None,
        require_complete: bool = False,
    ) -> List[RawCashFlowRecord]:
        requested_account = str(account).strip() if account is not None else None
        requested_record_id = str(record_id).strip() if record_id is not None else None
        if account is not None and not requested_account:
            raise ValueError("account must not be blank")
        if record_id is not None and not requested_record_id:
            raise ValueError("record_id must not be blank")
        if requested_account is not None and requested_record_id is not None:
            raise ValueError("account and record_id are mutually exclusive")
        fetched_at = datetime.now(UTC)
        with self._conn_manager.read_connection() as conn:
            return self._raw_cash_flows_in_conn(
                conn,
                account=requested_account,
                record_id=requested_record_id,
                fetched_at=fetched_at,
            )

    def get_cash_flow(self, record_id: str) -> Optional[CashFlow]:
        records = self.get_raw_cash_flows(record_id=record_id)
        if not records:
            return None
        raw = records[0]
        return _dict_to_cash_flow({**raw.canonical_fields(), "record_id": raw.record_id})

    def get_cash_flows(
        self,
        account: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> List[CashFlow]:
        records = self.get_raw_cash_flows(account=account)
        cash_flows: list[CashFlow] = []
        for record in records:
            cf = _dict_to_cash_flow({**record.canonical_fields(), "record_id": record.record_id})
            if start_date and cf.flow_date and cf.flow_date < start_date:
                continue
            if end_date and cf.flow_date and cf.flow_date > end_date:
                continue
            cash_flows.append(cf)
        cash_flows.sort(key=lambda c: c.flow_date or date.min, reverse=True)
        return cash_flows

    def add_cash_flow(
        self,
        facts: CompletedCashFlowFacts,
        *,
        client_request_id: Optional[str] = None,
        request_digest: Optional[str] = None,
        record_id: Optional[str] = None,
    ) -> CashFlow:
        if not isinstance(facts, CompletedCashFlowFacts):
            raise TypeError("add_cash_flow requires CompletedCashFlowFacts")
        facts = CompletedCashFlowFacts.require(
            RawCashFlowRecord(
                record_id=facts.record_id,
                raw_fields={
                    "flow_date": facts.flow_date,
                    "account": facts.account,
                    "broker": facts.broker,
                    "amount": facts.amount,
                    "currency": facts.currency,
                    "flow_type": facts.flow_type,
                    "cny_amount": facts.cny_amount,
                    "dedup_key": facts.dedup_key,
                    "exchange_rate": facts.exchange_rate,
                    "source": facts.source,
                    "remark": facts.remark,
                    "updated_at": facts.updated_at,
                },
                source="application-write",
            )
        )
        validate_cash_amount(facts.amount, field_name="amount")
        validate_cash_amount(facts.cny_amount, field_name="cny_amount")

        lock_key = f"cash_flow:{facts.account}:{facts.dedup_key}"
        with process_lock(lock_key, data_dir=self._conn_manager.quiesce_data_dir):
            with self._conn_manager.write_transaction() as conn:
                existing = conn.execute(
                    "SELECT * FROM cash_flow WHERE dedup_key = ?",
                    (facts.dedup_key,),
                ).fetchone()
                if existing is not None:
                    raw_existing = _row_to_raw_cash_flow_record(
                        existing,
                        fetched_at=datetime.now(UTC),
                    )
                    existing_facts = CompletedCashFlowFacts.require(raw_existing)
                    logging.getLogger(__name__).info(
                        "[防重保护] 发现相同内容出入金(dedup_key=%s)，跳过创建",
                        facts.dedup_key,
                    )
                    return existing_facts.with_record_id(
                        raw_existing.record_id,
                        replayed=True,
                    ).to_cash_flow()

                now_utc = utc_now_iso()
                ensure_account_in_tx(conn, facts.account, now_utc=now_utc)
                new_record_id = (
                    str(record_id).strip()
                    if record_id is not None
                    else (str(facts.record_id).strip() or f"cf_{uuid.uuid4().hex[:16]}")
                )
                source_updated_at, source_updated_at_raw_json, _ = encode_source_timestamp(facts.updated_at)
                conn.execute(
                    """
                    INSERT INTO cash_flow(
                        record_id, flow_date, account, broker, amount, currency,
                        flow_type, exchange_rate, cny_amount, dedup_key, source,
                        remark, client_request_id, request_digest,
                        source_updated_at, created_at_utc, updated_at_utc, imported_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        new_record_id,
                        facts.flow_date.isoformat(),
                        facts.account,
                        facts.broker,
                        canonical_decimal_text(facts.amount, field_name="amount"),
                        facts.currency,
                        facts.flow_type,
                        canonical_decimal_text(facts.exchange_rate, field_name="exchange_rate"),
                        canonical_decimal_text(facts.cny_amount, field_name="cny_amount"),
                        facts.dedup_key,
                        facts.source,
                        facts.remark,
                        client_request_id,
                        request_digest,
                        source_updated_at,
                        now_utc,
                        now_utc,
                    ),
                )
                if _table_has_column(conn, "cash_flow", "source_updated_at_raw_json"):
                    conn.execute("UPDATE cash_flow SET source_updated_at_raw_json = ? WHERE record_id = ?", (source_updated_at_raw_json, new_record_id))
                bump_write_seq(conn)
                return facts.with_record_id(new_record_id).to_cash_flow()

    def list_manual_scope_candidates(
        self,
        *,
        account: str,
        flow_date: str | date,
        currency: str,
    ) -> List[RawCashFlowRecord]:
        """Query wide manual scope via idx_cash_flow_manual_scope(account, flow_date, currency)."""
        date_str = flow_date.isoformat() if isinstance(flow_date, date) else str(flow_date)[:10]
        fetched_at = datetime.now(UTC)
        with self._conn_manager.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM cash_flow
                WHERE account = ? AND flow_date = ? AND currency = ?
                ORDER BY record_id ASC
                """,
                (str(account), date_str, str(currency).upper()),
            ).fetchall()
        return [_row_to_raw_cash_flow_record(row, fetched_at=fetched_at) for row in rows]

    def find_by_client_request_id(self, client_request_id: str) -> Optional[dict[str, Any]]:
        cleaned = str(client_request_id or "").strip()
        if not cleaned:
            return None
        with self._conn_manager.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM cash_flow WHERE client_request_id = ?",
                (cleaned,),
            ).fetchone()
        if row is None:
            return None
        return {
            "record": _row_to_raw_cash_flow_record(row, fetched_at=datetime.now(UTC)),
            "client_request_id": row["client_request_id"],
            "request_digest": row["request_digest"],
        }

    def get_cash_flow_aggs(self, account: str) -> Dict[str, Any]:
        """Aggregate cash flows in Python Decimal (never SQL SUM on TEXT)."""
        records = self.get_raw_cash_flows(account=account)
        flows: List[Dict[str, Any]] = []
        daily_dec: Dict[str, Decimal] = {}
        monthly_dec: Dict[str, Decimal] = {}
        yearly_dec: Dict[str, Decimal] = {}
        cumulative = Decimal("0")

        for record in records:
            facts = CompletedCashFlowFacts.require(record)
            amount_dec = facts.cny_amount
            ds = facts.flow_date.strftime("%Y-%m-%d")
            ym = facts.flow_date.strftime("%Y-%m")
            yy = facts.flow_date.strftime("%Y")
            daily_dec[ds] = (daily_dec.get(ds, Decimal("0")) + amount_dec).quantize(
                CASH_FLOW_MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )
            monthly_dec[ym] = (monthly_dec.get(ym, Decimal("0")) + amount_dec).quantize(
                CASH_FLOW_MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )
            yearly_dec[yy] = (yearly_dec.get(yy, Decimal("0")) + amount_dec).quantize(
                CASH_FLOW_MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )
            cumulative = (cumulative + amount_dec).quantize(
                CASH_FLOW_MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )
            flows.append({
                "date": ds,
                "record_id": record.record_id,
                "cny_amount": float(amount_dec),
                "updated_at": record.raw_fields.get("updated_at"),
            })

        flows.sort(key=lambda item: (str(item.get("date") or ""), str(item.get("record_id") or "")))
        last_record = dict(flows[-1]) if flows else None
        return {
            "account": account,
            "daily": {k: float(v) for k, v in daily_dec.items()},
            "monthly": {k: float(v) for k, v in monthly_dec.items()},
            "yearly": {k: float(v) for k, v in yearly_dec.items()},
            "cumulative": float(cumulative),
            "flow_count": len(flows),
            "flows": flows,
            "last_record": last_record,
            "latest_updated_at": (last_record or {}).get("updated_at") if last_record else None,
        }

    def get_total_cash_flow_cny(self, account: str) -> float:
        return float(self.get_cash_flow_aggs(account)["cumulative"])

    def audit_cash_flow_duplicates(
        self,
        *,
        account: Optional[str] = None,
    ) -> Dict[str, Any]:
        requested_account = str(account).strip() if account is not None else None
        if account is not None and not requested_account:
            raise ValueError("account must not be blank")
        records = self.get_raw_cash_flows(account=requested_account)
        audit = CashFlowManualDatasetAudit.build(records)
        invalid_rows = []
        for record in records:
            issues = audit.issues_for(record.record_id)
            if issues:
                invalid_rows.append({
                    "record_id": record.record_id,
                    "issues": [issue.as_dict() for issue in issues],
                })
        groups = [group.as_dict() for group in audit.duplicate_groups]
        return {
            "success": True,
            "read_only": True,
            "account": requested_account,
            "scanned": len(records),
            "duplicate_group_count": len(groups),
            "duplicate_record_count": sum(int(group["record_count"]) for group in groups),
            "duplicate_groups": groups,
            "invalid_count": len(invalid_rows),
            "invalid_rows": invalid_rows,
        }

    def reconcile_cash_flows(
        self,
        account: Optional[str] = None,
        *,
        dry_run: bool = True,
        fx_rates: Optional[Dict[str, Any]] = None,
        record_id: Optional[str] = None,
        manual_exchange_rate: Optional[float] = None,
        rate_date: Optional[date] = None,
        rate_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not dry_run and fx_rates:
            raise ValueError(
                "provider FX apply requires the application confirmation workflow; "
                "repository-level apply is refused"
            )
        requested_account = str(account).strip() if account is not None else None
        requested_record_id = str(record_id).strip() if record_id is not None else None
        if account is not None and not requested_account:
            raise ValueError("account must not be blank")
        if record_id is not None and not requested_record_id:
            raise ValueError("record_id must not be blank")
        manual_rate, resolved_rate_date, resolved_rate_source = (
            self._validate_manual_fx_evidence(
                record_id=requested_record_id,
                manual_exchange_rate=manual_exchange_rate,
                rate_date=rate_date,
                rate_source=rate_source,
            )
        )

        records = self.get_raw_cash_flows(account=requested_account)
        initial = self._build_reconcile_plan(
            records,
            account=requested_account,
            record_id=requested_record_id,
            fx_rates=dict(fx_rates or {}),
            manual_exchange_rate=manual_rate,
            rate_date=resolved_rate_date,
            rate_source=resolved_rate_source,
        )
        if dry_run:
            return self._public_reconcile_result(
                initial,
                dry_run=True,
                change_count=len(initial["update_payloads"]),
                updated_count=0,
            )

        update_payloads = list(initial["update_payloads"])
        updated_count = 0
        if update_payloads:
            with self._conn_manager.write_transaction() as conn:
                now_utc = utc_now_iso()
                for item in update_payloads:
                    fields = item["fields"]
                    db_updates: dict[str, Any] = {"updated_at_utc": now_utc}
                    for key, value in fields.items():
                        if key == "cny_amount" and value is not None:
                            validated_cny = validate_cash_amount(value, field_name="cny_amount")
                            db_updates[key] = canonical_decimal_text(validated_cny, field_name=key)
                        elif key == "exchange_rate" and value is not None:
                            db_updates[key] = canonical_decimal_text(value, field_name=key)
                        else:
                            db_updates[key] = value
                    set_clause = ", ".join(f"{col} = ?" for col in db_updates)
                    cursor = conn.execute(
                        f"UPDATE cash_flow SET {set_clause} WHERE record_id = ?",
                        [*db_updates.values(), item["record_id"]],
                    )
                    if cursor.rowcount != 1:
                        raise RuntimeError(
                            f"cash_flow reconcile update missing row: {item['record_id']}"
                        )
                    updated_count += 1
                if updated_count:
                    bump_write_seq(conn)

        readback_records = self.get_raw_cash_flows(account=requested_account)
        readback = self._build_reconcile_plan(
            readback_records,
            account=requested_account,
            record_id=requested_record_id,
            fx_rates={},
            manual_exchange_rate=manual_rate,
            rate_date=resolved_rate_date,
            rate_source=resolved_rate_source,
        )
        initial_rows = {str(row.get("record_id") or ""): row for row in initial["rows"]}
        readback_rows = {str(row.get("record_id") or ""): row for row in readback["rows"]}
        for expected_rid, initial_row in initial_rows.items():
            if expected_rid not in readback_rows:
                readback["rows"].append({
                    "record_id": expected_rid,
                    "status": "error",
                    "reason_code": "cash_flow_readback_missing",
                    "error": "cash_flow row missing from fresh post-write readback",
                    "updates": {},
                    "readback_verified": False,
                })
                continue
            if initial_row.get("updates"):
                readback_rows[expected_rid]["applied_updates"] = dict(initial_row["updates"])
        return self._public_reconcile_result(
            readback,
            dry_run=False,
            change_count=len(update_payloads),
            updated_count=updated_count,
        )

    def delete_cash_flow_by_record_id(self, record_id: str) -> bool:
        cleaned = str(record_id or "").strip()
        if not cleaned:
            return False
        with self._conn_manager.write_transaction() as conn:
            cursor = conn.execute("DELETE FROM cash_flow WHERE record_id = ?", (cleaned,))
            if cursor.rowcount == 1:
                bump_write_seq(conn)
                return True
            return False

    # ========== Reconcile helpers (shared semantics with Feishu CashFlowRepository) ==========

    @staticmethod
    def _validate_manual_fx_evidence(
        *,
        record_id: Optional[str],
        manual_exchange_rate: Any,
        rate_date: Optional[date],
        rate_source: Optional[str],
    ) -> tuple[Optional[Decimal], Optional[date], Optional[str]]:
        values = (manual_exchange_rate, rate_date, rate_source)
        if not any(value is not None for value in values):
            return None, None, None
        if not record_id:
            raise ValueError("manual FX evidence requires record_id")
        if any(value in (None, "") for value in values):
            raise ValueError(
                "manual FX evidence requires exchange_rate, rate_date, and rate_source"
            )
        if not isinstance(rate_date, date) or isinstance(rate_date, datetime):
            raise ValueError("manual FX evidence rate_date must be a date")
        resolved_source = normalize_cash_flow_rate_source(rate_source)
        resolved_rate = SqliteCashFlowRepository._require_positive_rate(manual_exchange_rate)
        return resolved_rate, rate_date, resolved_source

    @staticmethod
    def _require_positive_rate(raw: Any) -> Decimal:
        if isinstance(raw, bool) or raw in (None, ""):
            raise ValueError("exchange_rate must be a finite positive Decimal")
        try:
            value = Decimal(str(raw).strip())
        except (InvalidOperation, AttributeError, TypeError, ValueError) as exc:
            raise ValueError("exchange_rate must be a finite positive Decimal") from exc
        if not value.is_finite() or value <= 0:
            raise ValueError("exchange_rate must be a finite positive Decimal")
        return value

    @staticmethod
    def _evidence_date(raw: Any) -> date:
        if isinstance(raw, datetime):
            return raw.astimezone(_BEIJING_TZ).date() if raw.tzinfo else raw.date()
        if isinstance(raw, date):
            return raw
        if isinstance(raw, bool):
            raise ValueError("exchange_rate_date is invalid")
        if isinstance(raw, str):
            return date.fromisoformat(raw.strip()[:10])
        raise ValueError("exchange_rate_date is invalid")

    @staticmethod
    def _decimal_matches(raw: Any, expected: Decimal, *, quant: Optional[Decimal] = None) -> bool:
        if isinstance(raw, bool) or raw in (None, ""):
            return False
        try:
            actual = Decimal(str(raw).strip())
            if not actual.is_finite():
                return False
            if quant is not None:
                actual = actual.quantize(quant, rounding=ROUND_HALF_UP)
                expected = expected.quantize(quant, rounding=ROUND_HALF_UP)
            return actual == expected
        except (InvalidOperation, AttributeError, TypeError, ValueError):
            return False

    def _build_reconcile_plan(
        self,
        records: List[RawCashFlowRecord],
        *,
        account: Optional[str],
        record_id: Optional[str],
        fx_rates: Dict[str, Any],
        manual_exchange_rate: Optional[Decimal],
        rate_date: Optional[date],
        rate_source: Optional[str],
    ) -> Dict[str, Any]:
        audit = CashFlowManualDatasetAudit.build(records)
        target_records = [
            record
            for record in records
            if record_id is None or record.record_id == record_id
        ]
        rows: List[Dict[str, Any]] = []
        update_payloads: List[Dict[str, Any]] = []

        for record in target_records:
            manual = audit.valid_by_record_id.get(record.record_id)
            if manual is None:
                issues = audit.issues_for(record.record_id)
                rows.append({
                    "record_id": record.record_id,
                    "status": "error",
                    "reason_code": "cash_flow_manual_validation_failed",
                    "error": "; ".join(f"{i.field}:{i.reason_code}" for i in issues),
                    "issues": [i.as_dict() for i in issues],
                    "fields": record.canonical_fields(),
                    "updates": {},
                    "readback_verified": False,
                })
                continue
            dup = audit.duplicate_by_record_id.get(record.record_id)
            if dup is not None:
                rows.append({
                    "record_id": record.record_id,
                    "account": manual.account,
                    "broker": manual.broker,
                    "flow_date": manual.flow_date.isoformat(),
                    "currency": manual.currency,
                    "amount": float(manual.amount),
                    "status": "error",
                    "reason_code": "cash_flow_expected_dedup_duplicate",
                    "error": "multiple cash_flow rows share the canonical manual identity",
                    "duplicate_group": dup.as_dict(),
                    "updates": {},
                    "readback_verified": False,
                })
                continue
            try:
                row = self._plan_reconcile_row(
                    record,
                    manual=manual,
                    fx_rates=fx_rates,
                    manual_exchange_rate=(
                        manual_exchange_rate if record_id == record.record_id else None
                    ),
                    rate_date=rate_date,
                    rate_source=rate_source,
                )
            except NumericDomainError:
                raise
            except (ArithmeticError, TypeError, ValueError) as exc:
                rows.append({
                    "record_id": record.record_id,
                    "account": manual.account,
                    "broker": manual.broker,
                    "flow_date": manual.flow_date.isoformat(),
                    "currency": manual.currency,
                    "amount": float(manual.amount),
                    "status": "error",
                    "reason_code": "cash_flow_reconcile_evidence_invalid",
                    "error": str(exc),
                    "updates": {},
                    "readback_verified": False,
                })
                continue
            db_updates = row.pop("_db_updates", None)
            rows.append(row)
            if db_updates:
                update_payloads.append({
                    "record_id": record.record_id,
                    "fields": dict(db_updates),
                })

        return {
            "account": account,
            "record_id": record_id,
            "source_scanned": len(records),
            "scanned": len(target_records),
            "rows": rows,
            "update_payloads": update_payloads,
            "duplicate_groups": [group.as_dict() for group in audit.duplicate_groups],
        }

    def _plan_reconcile_row(
        self,
        record: RawCashFlowRecord,
        *,
        manual: ManualCashFlowFacts,
        fx_rates: Dict[str, Any],
        manual_exchange_rate: Optional[Decimal],
        rate_date: Optional[date],
        rate_source: Optional[str],
    ) -> Dict[str, Any]:
        fields = record.canonical_fields()
        updates: Dict[str, Any] = {}
        warnings: List[str] = []
        expected_flow_type = manual.expected_flow_type
        current_flow_type = fields.get("flow_type")
        if not isinstance(current_flow_type, str) or not current_flow_type.strip():
            updates["flow_type"] = expected_flow_type
        elif current_flow_type.strip().upper() != expected_flow_type:
            updates["flow_type"] = expected_flow_type
            warnings.append(
                f"flow_type={current_flow_type} differs from amount sign; expected {expected_flow_type}"
            )

        fx_evidence: Optional[Dict[str, str]] = None
        if manual.currency == "CNY":
            if manual_exchange_rate is not None:
                raise ValueError("manual FX evidence is not valid for CNY cash_flow")
            exchange_rate = Decimal("1")
        elif manual_exchange_rate is not None:
            if rate_date != manual.flow_date:
                raise ValueError(
                    f"exchange_rate_date must equal cash_flow flow_date: rate_date={rate_date}, flow_date={manual.flow_date}"
                )
            exchange_rate = manual_exchange_rate
            fx_evidence = {
                "exchange_rate_date": manual.flow_date.isoformat(),
                "exchange_rate_source": str(rate_source),
                "exchange_rate_evidence_type": "manual_supplement",
            }
        elif fields.get("exchange_rate") not in (None, ""):
            exchange_rate = self._require_positive_rate(fields.get("exchange_rate"))
        else:
            key = f"{manual.currency}CNY"
            evidence = fx_rates.get(key)
            if isinstance(evidence, dict):
                exchange_rate = self._require_positive_rate(evidence.get("rate"))
                evidence_date = self._evidence_date(evidence.get("date") or manual.flow_date)
                evidence_source = normalize_cash_flow_rate_source(evidence.get("source"))
            elif evidence is not None:
                exchange_rate = self._require_positive_rate(evidence)
                evidence_date = manual.flow_date
                evidence_source = normalize_cash_flow_rate_source("injected_historical_rate")
            else:
                raise ValueError(
                    f"historical FX evidence required for {manual.currency} on {manual.flow_date.isoformat()}"
                )
            if evidence_date != manual.flow_date:
                raise ValueError(
                    f"exchange_rate_date must equal cash_flow flow_date: rate_date={evidence_date}, flow_date={manual.flow_date}"
                )
            fx_evidence = {
                "exchange_rate_date": evidence_date.isoformat(),
                "exchange_rate_source": evidence_source,
                "exchange_rate_evidence_type": "provider",
            }
        exchange_rate = self._require_positive_rate(exchange_rate)
        validate_cash_amount(manual.amount, field_name="amount")

        db_updates: Dict[str, Any] = dict(updates)
        if not self._decimal_matches(fields.get("exchange_rate"), exchange_rate):
            updates["exchange_rate"] = float(exchange_rate)
            db_updates["exchange_rate"] = exchange_rate
        with localcontext() as ctx:
            ctx.prec = 80
            expected_cny_amount = (manual.amount * exchange_rate).quantize(
                CASH_FLOW_MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )
        validate_cash_amount(expected_cny_amount, field_name="cny_amount")
        if not self._decimal_matches(
            fields.get("cny_amount"),
            expected_cny_amount,
            quant=CASH_FLOW_MONEY_QUANT,
        ):
            updates["cny_amount"] = float(expected_cny_amount)
            db_updates["cny_amount"] = expected_cny_amount

        expected_dedup_key = manual.expected_dedup_key
        if fields.get("dedup_key") != expected_dedup_key:
            updates["dedup_key"] = expected_dedup_key
            db_updates["dedup_key"] = expected_dedup_key
        current_source = fields.get("source")
        if not isinstance(current_source, str) or not current_source.strip():
            updates["source"] = "manual"
            db_updates["source"] = "manual"

        completed_fields = {
            **fields,
            **updates,
            "flow_date": manual.flow_date,
            "account": manual.account,
            "broker": manual.broker,
            "amount": manual.amount,
            "currency": manual.currency,
            "flow_type": expected_flow_type,
            "exchange_rate": exchange_rate,
            "cny_amount": expected_cny_amount,
            "dedup_key": expected_dedup_key,
            "source": updates.get("source", fields.get("source")),
        }
        completed = CompletedCashFlowFacts.require(
            RawCashFlowRecord(
                record_id=record.record_id,
                raw_fields=completed_fields,
                source="reconcile-plan",
            )
        )
        fingerprint = cash_flow_generated_fingerprint(completed)
        observed = not updates
        row = {
            "record_id": record.record_id,
            "account": manual.account,
            "broker": manual.broker,
            "flow_date": manual.flow_date.isoformat(),
            "currency": manual.currency,
            "amount": float(manual.amount),
            "flow_type": expected_flow_type,
            "exchange_rate": float(exchange_rate),
            "cny_amount": float(expected_cny_amount),
            "expected_dedup_key": expected_dedup_key,
            "expected_generated_fingerprint": fingerprint,
            "generated_fingerprint": fingerprint if observed else None,
            "source_hash": fingerprint if observed else None,
            "requires_fx_confirmation": manual.currency != "CNY",
            "status": "ok" if observed else "pending",
            "completion_state": "completed" if observed else "proposed",
            "readback_verified": observed,
            "updates": updates,
            "_db_updates": db_updates,
        }
        if fx_evidence is not None:
            row["fx_evidence"] = fx_evidence
        if warnings:
            row["warnings"] = warnings
        return row

    @staticmethod
    def _public_reconcile_result(
        plan: Dict[str, Any],
        *,
        dry_run: bool,
        change_count: int,
        updated_count: int,
    ) -> Dict[str, Any]:
        rows = list(plan["rows"])
        error_count = sum(1 for row in rows if row.get("status") == "error")
        completed_count = sum(1 for row in rows if row.get("completion_state") == "completed")
        readback_verified = all(bool(row.get("readback_verified")) for row in rows) and (
            bool(rows) or plan.get("record_id") is None
        )
        success = bool(dry_run or readback_verified)
        result = {
            "success": success,
            "dry_run": dry_run,
            "account": plan.get("account"),
            "record_id": plan.get("record_id"),
            "source_scanned": int(plan.get("source_scanned") or 0),
            "scanned": int(plan.get("scanned") or 0),
            "change_count": int(change_count),
            "updated_count": int(updated_count),
            "completed_count": completed_count,
            "error_count": error_count,
            "readback_verified": readback_verified,
            "partial_write_possible": bool(not dry_run and updated_count and not readback_verified),
            "duplicate_groups": list(plan.get("duplicate_groups") or ()),
            "rows": rows,
        }
        if not success:
            result.update({
                "reason_code": "cash_flow_readback_not_verified",
                "error": "cash_flow apply did not produce a unique completed fresh readback",
            })
        return result
