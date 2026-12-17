"""SQLite repository for nav_history with lossless details.finality & CAS maintenance."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import sqlite3
from typing import Any, Dict, List, Mapping, Optional
import uuid

from src.feishu.repositories.nav_history_repository import NavHistoryReadIntegrityError
from src.models import MONEY_QUANT, NAVHistory, NAV_QUANT, WEIGHT_QUANT
from src.process_lock import nav_history_lock_key, process_lock
from src.time_utils import bj_today

from ..connection import (
    decode_source_timestamp,
    SqliteConnectionManager,
    canonical_decimal_text,
    parse_strict_decimal,
    utc_now_iso,
)
from ..migrations import bump_write_seq
from .accounts import ensure_account_in_tx


NAV_MONEY_FIELDS = frozenset({
    "total_value",
    "cash_value",
    "stock_value",
    "fund_value",
    "cn_stock_value",
    "us_stock_value",
    "hk_stock_value",
    "shares",
    "cash_flow",
    "share_change",
    "pnl",
    "mtd_pnl",
    "ytd_pnl",
})
NAV_UNIT_FIELDS = frozenset({"nav", "mtd_nav_change", "ytd_nav_change"})
NAV_WEIGHT_FIELDS = frozenset({"stock_weight", "cash_weight"})
NAV_DERIVED_PATCH_FIELDS = frozenset({
    "stock_weight",
    "cash_weight",
    "shares",
    "nav",
    "cash_flow",
    "share_change",
    "pnl",
    "mtd_nav_change",
    "ytd_nav_change",
    "mtd_pnl",
    "ytd_pnl",
})
NAV_MAINTENANCE_PATCH_FIELDS = NAV_DERIVED_PATCH_FIELDS | frozenset({"details"})
NAV_CANONICAL_FIELDS = (
    "date",
    "account",
    "total_value",
    "cash_value",
    "stock_value",
    "fund_value",
    "cn_stock_value",
    "us_stock_value",
    "hk_stock_value",
    "stock_weight",
    "cash_weight",
    "shares",
    "nav",
    "cash_flow",
    "share_change",
    "mtd_nav_change",
    "ytd_nav_change",
    "pnl",
    "mtd_pnl",
    "ytd_pnl",
    "details",
    "updated_at",
)


def _normalize_nav_date(nav_date: Any) -> date:
    if isinstance(nav_date, datetime):
        return nav_date.date()
    if isinstance(nav_date, date):
        return nav_date
    if isinstance(nav_date, str):
        return date.fromisoformat(nav_date[:10])
    raise ValueError(f"invalid nav date: {nav_date!r}")


def _quantize_nav_field_text(field_name: str, value: Any) -> Optional[str]:
    if value is None:
        return None
    dec = parse_strict_decimal(value, field_name=field_name)
    if field_name in NAV_MONEY_FIELDS:
        dec = dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    elif field_name in NAV_UNIT_FIELDS:
        dec = dec.quantize(NAV_QUANT, rounding=ROUND_HALF_UP)
    elif field_name in NAV_WEIGHT_FIELDS:
        dec = dec.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_UP)
    return canonical_decimal_text(dec, field_name=field_name)


def _dump_details_json(details: Any) -> Optional[str]:
    if details is None:
        return None
    if not isinstance(details, Mapping):
        raise ValueError("nav_history details must be a JSON object")
    return json.dumps(dict(details), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_details_json(raw: Any) -> Optional[Dict[str, Any]]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str):
        raise ValueError("nav_history details_json must be a JSON string")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("nav_history details_json must decode to an object")
    return parsed


def validate_nav_write(nav: NAVHistory) -> date:
    """Validate a full NAV row before persisting (exact parity with FeishuStorage)."""
    parsed_date = _normalize_nav_date(nav.date)
    nav.date = parsed_date
    if not getattr(nav, "account", None) or not str(nav.account).strip():
        raise ValueError("nav_history write validation failed: account is required")
    if nav.total_value is None:
        raise ValueError("nav_history write validation failed: total_value is required")
    tv = parse_strict_decimal(nav.exact_decimal("total_value"), field_name="total_value")
    if tv <= 0:
        raise ValueError("nav_history write validation failed: total_value must be > 0")

    details = getattr(nav, "details", None)
    status = str(details.get("status") or "").upper() if isinstance(details, dict) else ""
    if status == "CLOSED":
        if nav.shares is None:
            raise ValueError("nav_history write validation failed: shares is required when status=CLOSED")
        if parse_strict_decimal(nav.exact_decimal("shares"), field_name="shares") != 0:
            raise ValueError("nav_history write validation failed: shares must be 0 when status=CLOSED")
        if nav.nav is None:
            raise ValueError("nav_history write validation failed: nav is required when status=CLOSED")
        return parsed_date

    if nav.shares is None:
        raise ValueError("nav_history write validation failed: shares is required")
    if nav.nav is None:
        raise ValueError("nav_history write validation failed: nav is required")
    if parse_strict_decimal(nav.exact_decimal("shares"), field_name="shares") <= 0:
        raise ValueError("nav_history write validation failed: shares must be > 0")
    if parse_strict_decimal(nav.exact_decimal("nav"), field_name="nav") <= 0:
        raise ValueError("nav_history write validation failed: nav must be > 0")
    return parsed_date


def _row_to_nav(
    row: sqlite3.Row,
    *,
    scoped_account: str = "",
    row_index: int = 0,
    source: str = "sqlite",
) -> NAVHistory:
    record_id = row["record_id"]
    try:
        if not isinstance(record_id, str) or not record_id.strip():
            raise ValueError("record_id is required")
        account = row["account"]
        if not isinstance(account, str) or not account.strip():
            raise ValueError("account is required")
        if scoped_account and account != scoped_account:
            raise ValueError(f"account scope mismatch: expected={scoped_account}, actual={account}")
        nav_date = _normalize_nav_date(row["date"])
        details = _parse_details_json(row["details_json"])

        def _opt(name: str) -> Optional[Decimal]:
            raw = row[name]
            if raw is None or raw == "":
                return None
            return parse_strict_decimal(raw, field_name=name)

        return NAVHistory(
            record_id=record_id,
            date=nav_date,
            account=account,
            total_value=parse_strict_decimal(row["total_value"], field_name="total_value"),
            cash_value=_opt("cash_value"),
            stock_value=_opt("stock_value"),
            fund_value=_opt("fund_value"),
            cn_stock_value=_opt("cn_stock_value"),
            us_stock_value=_opt("us_stock_value"),
            hk_stock_value=_opt("hk_stock_value"),
            stock_weight=_opt("stock_weight"),
            cash_weight=_opt("cash_weight"),
            shares=_opt("shares"),
            nav=_opt("nav"),
            cash_flow=_opt("cash_flow"),
            share_change=_opt("share_change"),
            mtd_nav_change=_opt("mtd_nav_change"),
            ytd_nav_change=_opt("ytd_nav_change"),
            pnl=_opt("pnl"),
            mtd_pnl=_opt("mtd_pnl"),
            ytd_pnl=_opt("ytd_pnl"),
            details=details,
        )
    except Exception as exc:
        raise NavHistoryReadIntegrityError(
            source=source,
            account=scoped_account or str(row["account"] or ""),
            record_id=str(record_id) if record_id is not None else None,
            row_index=row_index,
            cause=exc,
        ) from exc


def _nav_db_values(nav: NAVHistory) -> dict[str, Any]:
    return {
        "total_value": _quantize_nav_field_text("total_value", nav.exact_decimal("total_value")),
        "shares": _quantize_nav_field_text("shares", nav.exact_decimal("shares")),
        "nav": _quantize_nav_field_text("nav", nav.exact_decimal("nav")),
        "cash_value": _quantize_nav_field_text("cash_value", nav.exact_decimal("cash_value")),
        "stock_value": _quantize_nav_field_text("stock_value", nav.exact_decimal("stock_value")),
        "fund_value": _quantize_nav_field_text("fund_value", nav.exact_decimal("fund_value")),
        "cn_stock_value": _quantize_nav_field_text("cn_stock_value", nav.exact_decimal("cn_stock_value")),
        "us_stock_value": _quantize_nav_field_text("us_stock_value", nav.exact_decimal("us_stock_value")),
        "hk_stock_value": _quantize_nav_field_text("hk_stock_value", nav.exact_decimal("hk_stock_value")),
        "stock_weight": _quantize_nav_field_text("stock_weight", nav.exact_decimal("stock_weight")),
        "cash_weight": _quantize_nav_field_text("cash_weight", nav.exact_decimal("cash_weight")),
        "cash_flow": _quantize_nav_field_text("cash_flow", nav.exact_decimal("cash_flow")),
        "share_change": _quantize_nav_field_text("share_change", nav.exact_decimal("share_change")),
        "mtd_nav_change": _quantize_nav_field_text("mtd_nav_change", nav.exact_decimal("mtd_nav_change")),
        "ytd_nav_change": _quantize_nav_field_text("ytd_nav_change", nav.exact_decimal("ytd_nav_change")),
        "pnl": _quantize_nav_field_text("pnl", nav.exact_decimal("pnl")),
        "mtd_pnl": _quantize_nav_field_text("mtd_pnl", nav.exact_decimal("mtd_pnl")),
        "ytd_pnl": _quantize_nav_field_text("ytd_pnl", nav.exact_decimal("ytd_pnl")),
        "details_json": _dump_details_json(nav.details),
    }


def _nav_write_fields(
    nav: NAVHistory,
    *,
    is_existing: bool,
    preserve_none: bool,
) -> dict[str, Any]:
    """Return the exact DB columns written by INSERT or UPDATE for one NAV row."""
    values = _nav_db_values(nav)
    if is_existing and not preserve_none:
        return {col: val for col, val in values.items() if val is not None}
    return values


_NAV_BASELINE_COLUMNS = (
    "record_id",
    "account",
    "date",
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
    "details_json",
    "source_updated_at",
    "updated_at_utc",
)


def nav_row_baseline_info(
    conn: sqlite3.Connection,
    account: str,
    date_str: str,
) -> Dict[str, Any]:
    """Return exact identity and canonical content digest of a nav_history row (or absent)."""
    row = conn.execute(
        "SELECT * FROM nav_history WHERE account = ? AND date = ?",
        (str(account), str(date_str)),
    ).fetchone()
    if row is None:
        return {
            "exists": False,
            "record_id": None,
            "content_digest": None,
        }
    payload = {col: row[col] for col in _NAV_BASELINE_COLUMNS}
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "exists": True,
        "record_id": str(row["record_id"]),
        "content_digest": digest,
    }


def upsert_nav_in_tx(
    conn: sqlite3.Connection,
    nav: NAVHistory,
    *,
    overwrite_existing: bool,
    preserve_none: bool = True,
    now_utc: Optional[str] = None,
) -> tuple[str, bool]:
    """Insert or update one nav_history row inside an active BEGIN IMMEDIATE tx."""
    parsed_date = validate_nav_write(nav)
    date_str = parsed_date.isoformat()
    ts = now_utc or utc_now_iso()
    ensure_account_in_tx(conn, nav.account, now_utc=ts)
    existing = conn.execute(
        "SELECT record_id FROM nav_history WHERE account = ? AND date = ?",
        (nav.account, date_str),
    ).fetchone()

    if existing is not None:
        if not overwrite_existing:
            raise ValueError(
                f"nav_history 已存在同日记录，拒绝覆盖: account={nav.account}, date={parsed_date}"
            )
        record_id = str(existing["record_id"])
        update_cols = _nav_write_fields(
            nav,
            is_existing=True,
            preserve_none=preserve_none,
        )
        update_cols["updated_at_utc"] = ts
        set_clause = ", ".join(f"{col} = ?" for col in update_cols)
        conn.execute(
            f"UPDATE nav_history SET {set_clause} WHERE record_id = ?",
            [*update_cols.values(), record_id],
        )
        nav.record_id = record_id
        return record_id, True

    values = _nav_write_fields(nav, is_existing=False, preserve_none=preserve_none)

    record_id = str(nav.record_id or "").strip() or f"nav_{uuid.uuid4().hex[:16]}"
    conn.execute(
        """
        INSERT INTO nav_history(
            record_id, account, date, total_value, shares, nav,
            cash_value, stock_value, fund_value,
            cn_stock_value, us_stock_value, hk_stock_value,
            stock_weight, cash_weight, cash_flow, share_change,
            mtd_nav_change, ytd_nav_change, pnl, mtd_pnl, ytd_pnl,
            details_json, source_updated_at, created_at_utc, updated_at_utc, imported_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL)
        """,
        (
            record_id,
            nav.account,
            date_str,
            values["total_value"],
            values["shares"],
            values["nav"],
            values["cash_value"],
            values["stock_value"],
            values["fund_value"],
            values["cn_stock_value"],
            values["us_stock_value"],
            values["hk_stock_value"],
            values["stock_weight"],
            values["cash_weight"],
            values["cash_flow"],
            values["share_change"],
            values["mtd_nav_change"],
            values["ytd_nav_change"],
            values["pnl"],
            values["mtd_pnl"],
            values["ytd_pnl"],
            values["details_json"],
            ts,
            ts,
        ),
    )
    nav.record_id = record_id
    return record_id, False


class SqliteNavHistoryRepository:
    """SQLite nav_history repository matching PortfolioStorageProtocol."""

    NAV_DERIVED_PATCH_FIELDS = set(NAV_DERIVED_PATCH_FIELDS)
    NAV_MAINTENANCE_PATCH_FIELDS = set(NAV_MAINTENANCE_PATCH_FIELDS)

    def __init__(self, conn_manager: SqliteConnectionManager) -> None:
        self._conn_manager = conn_manager

    def _read_account_rows_in_conn(
        self,
        conn: sqlite3.Connection,
        account: str,
    ) -> List[NAVHistory]:
        rows = conn.execute(
            "SELECT * FROM nav_history WHERE account = ? ORDER BY date ASC",
            (str(account),),
        ).fetchall()
        return [
            _row_to_nav(row, scoped_account=str(account), row_index=idx)
            for idx, row in enumerate(rows)
        ]

    def preview_nav_write(
        self,
        nav: NAVHistory,
        *,
        overwrite_existing: bool = False,
    ) -> Dict[str, Any]:
        """Read-only write validation & overwrite check without re-acquiring nav_history lock."""
        parsed_date = validate_nav_write(nav)
        date_str = parsed_date.isoformat()
        with self._conn_manager.read_connection() as conn:
            baseline = nav_row_baseline_info(conn, nav.account, date_str)
        if baseline["exists"] and not overwrite_existing:
            raise ValueError(
                f"nav_history 已存在同日记录，拒绝覆盖: account={nav.account}, date={parsed_date}"
            )
        return {
            "existing": baseline["exists"],
            "record_id": baseline["record_id"],
            "nav_baseline": baseline,
            "fields": _nav_write_fields(
                nav,
                is_existing=baseline["exists"],
                preserve_none=True,
            ),
        }

    def write_nav_record(
        self,
        nav: NAVHistory,
        overwrite_existing: bool = False,
        dry_run: bool = False,
    ) -> Any:
        if dry_run:
            return self.preview_nav_write(nav, overwrite_existing=overwrite_existing)
        with process_lock(
            nav_history_lock_key(),
            data_dir=self._conn_manager.quiesce_data_dir,
        ):
            with self._conn_manager.write_transaction() as conn:
                upsert_nav_in_tx(
                    conn,
                    nav,
                    overwrite_existing=overwrite_existing,
                    preserve_none=True,
                )
                bump_write_seq(conn)
            return None

    def write_nav_records(
        self,
        nav_list: List[NAVHistory],
        mode: str = "replace",
        allow_partial: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        if mode not in ("replace", "upsert"):
            raise ValueError("mode must be 'replace' or 'upsert'")
        if not nav_list:
            return {
                "mode": mode,
                "total": 0,
                "updated": 0,
                "created": 0,
                "preloaded_accounts": [],
                "accounts": {},
                "errors": [],
                **({"dry_run": True, "previews": []} if dry_run else {}),
            }

        grouped: Dict[str, List[NAVHistory]] = {}
        for nav in nav_list:
            if not nav:
                continue
            validate_nav_write(nav)
            grouped.setdefault(nav.account, []).append(nav)

        preserve_none = mode == "replace"
        if dry_run:
            previews: List[Dict[str, Any]] = []
            account_results: Dict[str, Dict[str, Any]] = {}
            total_updated = 0
            total_created = 0
            with self._conn_manager.read_connection() as conn:
                for account in sorted(grouped):
                    by_date = {n.date.isoformat(): n for n in grouped[account]}
                    updated_n = created_n = 0
                    for ds in sorted(by_date):
                        nav = by_date[ds]
                        existing = conn.execute(
                            "SELECT record_id FROM nav_history WHERE account = ? AND date = ?",
                            (account, ds),
                        ).fetchone()
                        is_existing = existing is not None
                        previews.append({
                            "account": account,
                            "date": ds,
                            "existing": is_existing,
                            "fields": _nav_write_fields(
                                nav,
                                is_existing=is_existing,
                                preserve_none=preserve_none,
                            ),
                        })
                        if is_existing:
                            updated_n += 1
                        else:
                            created_n += 1
                    total_updated += updated_n
                    total_created += created_n
                    account_results[account] = {
                        "updated": updated_n,
                        "created": created_n,
                        "total": len(by_date),
                    }
            return {
                "mode": mode,
                "total": len(nav_list),
                "updated": total_updated,
                "created": total_created,
                "preloaded_accounts": sorted(grouped),
                "accounts": account_results,
                "errors": [],
                "dry_run": True,
                "previews": previews,
            }

        with process_lock(
            nav_history_lock_key(),
            data_dir=self._conn_manager.quiesce_data_dir,
        ):
            total_updated = 0
            total_created = 0
            account_results = {}
            with self._conn_manager.write_transaction() as conn:
                now_utc = utc_now_iso()
                for account in sorted(grouped):
                    by_date = {n.date.isoformat(): n for n in grouped[account]}
                    updated_n = created_n = 0
                    for ds in sorted(by_date):
                        _, was_existing = upsert_nav_in_tx(
                            conn,
                            by_date[ds],
                            overwrite_existing=True,
                            preserve_none=preserve_none,
                            now_utc=now_utc,
                        )
                        if was_existing:
                            updated_n += 1
                        else:
                            created_n += 1
                    total_updated += updated_n
                    total_created += created_n
                    account_results[account] = {
                        "updated": updated_n,
                        "created": created_n,
                        "total": len(by_date),
                    }
                if total_updated or total_created:
                    bump_write_seq(conn)
            return {
                "mode": mode,
                "total": len(nav_list),
                "updated": total_updated,
                "created": total_created,
                "preloaded_accounts": sorted(grouped),
                "accounts": account_results,
                "errors": [],
            }

    def get_nav_history(
        self,
        account: str,
        days: int = 365,
        *,
        fresh: bool = False,
    ) -> List[NAVHistory]:
        start_date = bj_today() - timedelta(days=days)
        with self._conn_manager.read_connection() as conn:
            navs = self._read_account_rows_in_conn(conn, account)
        return [item for item in navs if item.date and item.date >= start_date]

    def get_latest_nav(self, account: str) -> Optional[NAVHistory]:
        with self._conn_manager.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM nav_history WHERE account = ? ORDER BY date DESC LIMIT 1",
                (str(account),),
            ).fetchone()
        return _row_to_nav(row, scoped_account=str(account)) if row is not None else None

    def get_nav_on_date(self, account: str, nav_date: Any) -> Optional[NAVHistory]:
        parsed = _normalize_nav_date(nav_date)
        with self._conn_manager.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM nav_history WHERE account = ? AND date = ?",
                (str(account), parsed.isoformat()),
            ).fetchone()
        return _row_to_nav(row, scoped_account=str(account)) if row is not None else None

    def get_latest_nav_before(self, account: str, before_date: Any) -> Optional[NAVHistory]:
        parsed = _normalize_nav_date(before_date)
        with self._conn_manager.read_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM nav_history
                WHERE account = ? AND date < ?
                ORDER BY date DESC LIMIT 1
                """,
                (str(account), parsed.isoformat()),
            ).fetchone()
        return _row_to_nav(row, scoped_account=str(account)) if row is not None else None

    def get_total_shares(self, account: str) -> float:
        latest = self.get_latest_nav(account)
        return float(latest.shares) if latest and latest.shares is not None else 0.0

    def audit_nav_history_duplicates(self, account: Optional[str] = None) -> Dict[str, Any]:
        with self._conn_manager.read_connection() as conn:
            if account:
                rows = conn.execute(
                    "SELECT * FROM nav_history WHERE account = ? ORDER BY date ASC",
                    (str(account),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM nav_history ORDER BY account ASC, date ASC"
                ).fetchall()
            for idx, row in enumerate(rows):
                _row_to_nav(row, scoped_account=str(account or ""), row_index=idx)
        return {
            "success": True,
            "account": account,
            "record_count": len(rows),
            "duplicate_group_count": 0,
            "duplicate_record_count": 0,
            "duplicates": [],
        }

    def read_nav_maintenance_rows(self, account: str) -> List[Dict[str, Any]]:
        """Read complete NAV rows with explicit null vs value states and strict integrity checks."""
        with self._conn_manager.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM nav_history WHERE account = ? ORDER BY date ASC",
                (str(account),),
            ).fetchall()
        result: List[Dict[str, Any]] = []
        for idx, row in enumerate(rows):
            nav = _row_to_nav(
                row,
                scoped_account=str(account),
                row_index=idx,
                source="sqlite_maintenance",
            )
            nav_dump = nav.model_dump(mode="python")
            states: Dict[str, Dict[str, Any]] = {}
            for field in NAV_CANONICAL_FIELDS:
                if field == "updated_at":
                    raw_val = decode_source_timestamp(row, raw_col="source_updated_at_raw_json", text_col="source_updated_at")
                    if raw_val in (None, ""):
                        states[field] = {"state": "null"}
                    else:
                        states[field] = {"state": "value", "value": raw_val}
                elif field == "details":
                    if row["details_json"] in (None, ""):
                        states[field] = {"state": "null"}
                    else:
                        states[field] = {"state": "value", "value": nav.details}
                elif field == "date":
                    states[field] = {"state": "value", "value": nav.date.isoformat()}
                else:
                    raw_val = row[field]
                    if raw_val in (None, ""):
                        states[field] = {"state": "null"}
                    else:
                        states[field] = {"state": "value", "value": nav_dump.get(field)}
            result.append({
                "nav": nav,
                "record_id": nav.record_id,
                "date": nav.date,
                "field_states": states,
            })
        result.sort(key=lambda item: item["date"])
        return result

    def _patch_nav_fields_in_tx(
        self,
        conn: sqlite3.Connection,
        record_id: str,
        fields: Mapping[str, Any],
        *,
        allowed_fields: set[str] | frozenset[str],
    ) -> Dict[str, Any]:
        illegal = sorted(set(fields) - set(allowed_fields))
        if illegal:
            raise ValueError(
                f"update_nav_fields: illegal field(s): {illegal}. allowed={sorted(allowed_fields)}"
            )
        db_updates: Dict[str, Any] = {}
        public_fields: Dict[str, Any] = {}
        for key, value in fields.items():
            if key == "details":
                db_updates["details_json"] = _dump_details_json(value)
                public_fields["details"] = value
            else:
                text_val = _quantize_nav_field_text(key, value)
                db_updates[key] = text_val
                public_fields[key] = float(Decimal(text_val)) if text_val is not None else None
        if not db_updates:
            return {"record_id": record_id, "fields": public_fields}
        db_updates["updated_at_utc"] = utc_now_iso()
        set_clause = ", ".join(f"{col} = ?" for col in db_updates)
        cursor = conn.execute(
            f"UPDATE nav_history SET {set_clause} WHERE record_id = ?",
            [*db_updates.values(), str(record_id)],
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"nav_history patch record not found: {record_id}")
        bump_write_seq(conn)
        return {"record_id": record_id, "fields": public_fields}

    def patch_nav_derived_fields(
        self,
        record_id: str,
        fields: Dict[str, Any],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        illegal = sorted(set(fields) - NAV_DERIVED_PATCH_FIELDS)
        if illegal:
            raise ValueError(
                f"update_nav_fields: illegal field(s): {illegal}. allowed={sorted(NAV_DERIVED_PATCH_FIELDS)}"
            )
        if dry_run:
            return {"record_id": record_id, "fields": dict(fields)}
        with process_lock(
            nav_history_lock_key(),
            data_dir=self._conn_manager.quiesce_data_dir,
        ):
            with self._conn_manager.write_transaction() as conn:
                return self._patch_nav_fields_in_tx(
                    conn,
                    record_id,
                    fields,
                    allowed_fields=NAV_DERIVED_PATCH_FIELDS,
                )

    def patch_nav_maintenance_fields(
        self,
        record_id: str,
        field_states: Mapping[str, Any],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        illegal = sorted(set(field_states) - NAV_MAINTENANCE_PATCH_FIELDS)
        if illegal:
            raise ValueError(f"nav maintenance patch contains non-derived fields: {illegal}")
        fields: Dict[str, Any] = {}
        for field, envelope in field_states.items():
            if not isinstance(envelope, Mapping):
                raise TypeError(f"nav maintenance field state must be an object: {field}")
            state = envelope.get("state")
            if state not in {"missing", "null", "value"}:
                raise ValueError(f"invalid nav maintenance field state: {field}={state}")
            if state == "value" and "value" not in envelope:
                raise ValueError(f"nav maintenance value state has no value: {field}")
            value = envelope.get("value") if state == "value" else None
            if field == "details" and isinstance(value, dict):
                evidence_version = str(value.get("evidence_version") or "").strip().lower()
                snapshot_evidence = value.get("snapshot_evidence")
                snapshot_version = (
                    str((snapshot_evidence or {}).get("version") or "").strip().lower()
                    if isinstance(snapshot_evidence, dict)
                    else ""
                )
                snapshot_status = (
                    str((snapshot_evidence or {}).get("status") or "").strip().lower()
                    if isinstance(snapshot_evidence, dict)
                    else ""
                )
                if evidence_version in {"2", "v2"} or (
                    snapshot_version in {"2", "v2"} and snapshot_status == "complete"
                ):
                    raise ValueError(
                        "derived-only NAV maintenance cannot claim snapshot v2 complete"
                    )
            fields[field] = value
        if dry_run:
            return {"record_id": record_id, "fields": fields}
        with process_lock(
            nav_history_lock_key(),
            data_dir=self._conn_manager.quiesce_data_dir,
        ):
            with self._conn_manager.write_transaction() as conn:
                return self._patch_nav_fields_in_tx(
                    conn,
                    record_id,
                    fields,
                    allowed_fields=NAV_MAINTENANCE_PATCH_FIELDS,
                )

    def patch_nav_details(
        self,
        record_id: str,
        details: Dict[str, Any],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        if dry_run:
            return {"record_id": record_id, "fields": {"details": dict(details or {})}}
        with process_lock(
            nav_history_lock_key(),
            data_dir=self._conn_manager.quiesce_data_dir,
        ):
            with self._conn_manager.write_transaction() as conn:
                return self._patch_nav_fields_in_tx(
                    conn,
                    record_id,
                    {"details": dict(details or {})},
                    allowed_fields={"details"},
                )

    def patch_nav_cash_restatement(
        self,
        *,
        account: str,
        record_id: str,
        expected: Mapping[str, Any],
        target: Mapping[str, Any],
    ) -> Dict[str, Any]:
        from src.maintenance.nav_history_repair.common import (
            BASE_FIELDS,
            FieldState,
            MAINTENANCE_FIELDS,
        )

        complete = set(BASE_FIELDS) | set(MAINTENANCE_FIELDS)
        if set(expected) != complete or set(target) != complete:
            raise ValueError("cash restatement requires complete before/after states")
        before = {k: FieldState.from_envelope(v) for k, v in expected.items()}
        after = {k: FieldState.from_envelope(v) for k, v in target.items()}
        if any(before[k] != after[k] for k in set(BASE_FIELDS) - {"cash_value", "total_value"}):
            raise ValueError("cash restatement cannot change non-cash base facts")
        deltas = []
        for key in ("cash_value", "total_value"):
            if before[key].state != "value" or after[key].state != "value":
                raise ValueError("cash and total must be present")
            values = [Decimal(str(s.value)) for s in (before[key], after[key])]
            if any(not v.is_finite() for v in values):
                raise ValueError("cash and total must be finite")
            deltas.append(values[1] - values[0])
        if deltas[0] != deltas[1]:
            raise ValueError("cash and total restatement deltas must agree")
        changed = {k: s for k, s in after.items() if s != before[k]}

        with process_lock(
            nav_history_lock_key(),
            data_dir=self._conn_manager.quiesce_data_dir,
        ):
            with self._conn_manager.write_transaction() as conn:
                rows = conn.execute(
                    "SELECT * FROM nav_history WHERE account = ? AND record_id = ?",
                    (str(account), str(record_id)),
                ).fetchall()
                if len(rows) != 1:
                    raise ValueError("cash restatement target is not unique")
                row = rows[0]
                nav = _row_to_nav(row, scoped_account=str(account), source="sqlite_maintenance")
                nav_dump = nav.model_dump(mode="python")
                live: Dict[str, FieldState] = {}
                for field in complete:
                    if field == "details":
                        live[field] = (
                            FieldState.null()
                            if row["details_json"] in (None, "")
                            else FieldState.valued(nav.details)
                        )
                    else:
                        live[field] = (
                            FieldState.null()
                            if row[field] in (None, "")
                            else FieldState.valued(nav_dump.get(field))
                        )
                if live != before:
                    raise ValueError("cash restatement CAS conflict")
                return self._patch_nav_fields_in_tx(
                    conn,
                    record_id,
                    {k: s.value if s.state == "value" else None for k, s in changed.items()},
                    allowed_fields=NAV_MAINTENANCE_PATCH_FIELDS | {"cash_value", "total_value"},
                )

    def delete_nav_by_record_id(self, record_id: str) -> bool:
        cleaned = str(record_id or "").strip()
        if not cleaned:
            return False
        with process_lock(
            nav_history_lock_key(),
            data_dir=self._conn_manager.quiesce_data_dir,
        ):
            with self._conn_manager.write_transaction() as conn:
                cursor = conn.execute(
                    "DELETE FROM nav_history WHERE record_id = ?",
                    (cleaned,),
                )
                if cursor.rowcount == 1:
                    bump_write_seq(conn)
                    return True
                return False
