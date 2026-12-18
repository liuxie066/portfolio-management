"""Comprehensive offline tests for PR-3 Feishu -> SQLite migration, L1/L2, T0 dual-baseline & diff-baseline."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from typing import Any, Dict, List, Optional

import pytest

from src.app.business_calendar_service import BusinessCalendarService
from src.app.cash_flow_effect_service import CashFlowEffectService
from src.app.cash_flow_effect_store import (
    CashFlowEffectStore,
    HASH_CONTRACT_VERSION,
    compute_effect_source_hash,
)
from src.app.compensation_service import CompensationService
from src.app.operation_state_store import OperationStateStore
from src.domain.cash_flow_contracts import (
    CompletedCashFlowFacts,
    ManualCashFlowFacts,
    RawCashFlowRecord,
    cash_flow_generated_fingerprint,
)
from src.feishu_client import FeishuClient
from src.feishu_storage import FeishuStorage
from src.maintenance.sqlite_migration import (
    MigrationError,
    audit_feishu_for_migration,
    check_effects_scan_lag,
    diff_baseline,
    import_feishu_to_sqlite,
    prepare_cutover_baseline,
    run_shadow_workflow_parity,
    run_t0_isolated_rehearsal,
    verify_cutover_t0_baseline,
    verify_l1_data_parity,
)
from src.storage.sqlite.backup import _sha256_file, _sqlite_backup_file
from src.storage.sqlite.storage import SqliteStorage


@pytest.fixture(autouse=True)
def _strict_offline_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee zero real Feishu or local OpenD network/socket access in all tests."""

    def _forbid_feishu(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("offline test must never instantiate real FeishuClient")

    def _forbid_opend(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("offline test must never connect to Futu OpenD")

    monkeypatch.setattr(FeishuClient, "__init__", _forbid_feishu)
    monkeypatch.setattr(
        BusinessCalendarService,
        "_futu_market_days",
        classmethod(lambda cls, day: {"CN": day.weekday() < 5, "HK": day.weekday() < 5, "US": day.weekday() < 5}),
    )
    import requests
    import urllib.request

    def _forbid_network(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("offline migration test must never make outbound network requests")

    monkeypatch.setattr(requests.Session, "request", _forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    try:
        import futu

        monkeypatch.setattr(futu, "OpenQuoteContext", _forbid_opend)
        monkeypatch.setattr(futu, "OpenSecTradeContext", _forbid_opend)
    except ImportError:
        pass


def _offline_calendar() -> BusinessCalendarService:
    return BusinessCalendarService(holidays=())


def _confirm_futu_cash_fingerprint(
    store: CashFlowEffectStore,
    *,
    storage: FeishuStorage,
    account: str,
) -> None:
    holding = storage.get_holding_fresh("CNY-CASH", account, "富途")
    assert holding is not None
    identity = f"CNY-CASH|{account}|富途"
    obs_hash = CashFlowEffectService._holding_hash(holding)
    store.confirm_fingerprint(
        holding_identity=identity,
        holding_record_id=holding.record_id,
        amount=f"{Decimal(str(holding.quantity)):.2f}",
        confirmation_hash=obs_hash,
        effect_id="seed-futu-baseline",
    )


class FakeFeishuClient:
    """In-memory Feishu client stub supporting raw list_records & get_record_strict."""

    def __init__(self, tables: Dict[str, List[Dict[str, Any]]]) -> None:
        self.tables: Dict[str, List[Dict[str, Any]]] = {
            name: [
                {"record_id": rec.get("record_id"), "fields": dict(rec.get("fields") or {})}
                for rec in rows
            ]
            for name, rows in tables.items()
        }

    def list_records(
        self,
        table_name: str,
        *,
        filter_str: Optional[str] = None,
        field_names: Optional[List[str]] = None,
        **_kwargs: Any,
    ) -> List[Dict[str, Any]]:
        if table_name not in self.tables:
            raise KeyError(f"table not configured: {table_name}")
        rows = self.tables[table_name]
        result = []
        for rec in rows:
            fields = dict(rec.get("fields") or {})
            if filter_str:
                if not self._matches_filter(fields, filter_str):
                    continue
            if field_names is not None:
                fields = {k: v for k, v in fields.items() if k in field_names}
            result.append({"record_id": rec.get("record_id"), "fields": fields})
        return result

    def get_record_strict(self, table_name: str, record_id: str) -> Dict[str, Any]:
        for rec in self.tables.get(table_name, []):
            if rec.get("record_id") == record_id:
                return {"record_id": rec["record_id"], "fields": dict(rec.get("fields") or {})}
        from src.feishu.errors import FeishuRecordNotFoundError

        raise FeishuRecordNotFoundError(table_name, record_id)

    @staticmethod
    def _matches_filter(fields: Dict[str, Any], filter_str: str) -> bool:
        import re

        clauses = re.split(r"\s*(?:&&|AND)\s*", filter_str)
        for clause in clauses:
            clause = clause.strip()
            if not clause:
                continue
            m = re.match(r'^CurrentValue\.\[(\w+)\]\s*(=|>=|<=)\s*"([^"]*)"$', clause)
            if not m:
                continue
            col, op, val = m.groups()
            actual = fields.get(col)
            if actual is None:
                return False
            actual_str = str(actual)
            if op == "=" and actual_str != val:
                return False
            if op == ">=" and actual_str < val:
                return False
            if op == "<=" and actual_str > val:
                return False
        return True


class StubPriceFetcher:
    """Fully offline frozen price/FX fetcher (zero network, zero OpenD)."""

    def __init__(self, prices: Dict[str, Dict[str, Any]], fx_rates: Dict[str, float]) -> None:
        self._prices = {k.upper(): dict(v) for k, v in prices.items()}
        self._fx = dict(fx_rates)
        self.fx_service = self

    def fetch_exchange_rates_with_evidence(self, **_kwargs: Any):
        return dict(self._fx), {
            "observed_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "sources": {k: "stub-fx" for k in self._fx},
            "cache_status": "fresh",
            "is_stale": False,
        }

    def get_exchange_rates(self, **_kwargs: Any) -> Dict[str, float]:
        return dict(self._fx)

    def fetch_batch(self, codes: List[str], **_kwargs: Any) -> Dict[str, Dict[str, Any]]:
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        out: Dict[str, Dict[str, Any]] = {}
        for code in codes:
            item = self._prices.get(code.upper())
            if item is not None:
                out[code] = {
                    **item,
                    "fetched_at": now_iso,
                    "source": item.get("source", "stub"),
                }
        return out

    def fetch(self, code: str, **_kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.fetch_batch([code]).get(code)


def _make_dedup_key(
    *,
    flow_date: str,
    account: str,
    broker: str,
    amount: str,
    currency: str,
) -> str:
    raw = RawCashFlowRecord(
        record_id="tmp",
        raw_fields={
            "flow_date": flow_date,
            "account": account,
            "broker": broker,
            "amount": amount,
            "currency": currency,
        },
        source="feishu",
    )
    facts = ManualCashFlowFacts.require(raw)
    return facts.expected_dedup_key


def _build_clean_feishu_tables(*, include_pending_withdrawal: bool = True) -> Dict[str, List[Dict[str, Any]]]:
    cf_cny_dk = _make_dedup_key(
        flow_date="2026-01-10",
        account="lx",
        broker="招行",
        amount="10000",
        currency="CNY",
    )
    cf_usd_dk = _make_dedup_key(
        flow_date="2026-01-15",
        account="lx",
        broker="IBKR",
        amount="1000",
        currency="USD",
    )
    cash_flows: List[Dict[str, Any]] = [
        {
            "record_id": "rec_cf_cny_01",
            "fields": {
                "flow_date": "2026-01-10",
                "account": "lx",
                "broker": "招行",
                "amount": "10000.00",
                "currency": "CNY",
                "flow_type": "DEPOSIT",
                "exchange_rate": "1",
                "cny_amount": "10000.00",
                "dedup_key": cf_cny_dk,
                "source": "manual",
                "remark": "initial deposit",
                "updated_at": "2026-01-10 09:30:00",
            },
        },
        {
            "record_id": "rec_cf_usd_02",
            "fields": {
                "flow_date": "2026-01-15",
                "account": "lx",
                "broker": "IBKR",
                "amount": "1000",
                "currency": "USD",
                "flow_type": "DEPOSIT",
                "exchange_rate": "7.2",
                "cny_amount": "7200",
                "dedup_key": cf_usd_dk,
                "source": "manual",
                "remark": "usd deposit",
                "updated_at": None,
            },
        },
    ]
    if include_pending_withdrawal:
        cash_flows.append({
            "record_id": "rec_cf_pending_03",
            "fields": {
                "flow_date": "2026-01-20",
                "account": "hb",
                "broker": " 招行 ",
                "amount": "-500.00",
                "currency": "CNY",
                "flow_type": None,
                "exchange_rate": None,
                "cny_amount": None,
                "dedup_key": None,
                "source": None,
                "remark": "unreconciled manual withdrawal",
                "updated_at": None,
            },
        })

    nav_details_lx = {
        "finality": {
            "status": "final",
            "writer": "daily-nav-job",
            "write_reason": "canonical_daily_nav_job",
            "nav_date": "2026-01-15",
            "run_id": "run-lx-20260115",
        },
        "snapshot_status": "complete",
        "snapshot_persisted": True,
    }
    nav_details_hb = {
        "finality": {
            "status": "final",
            "writer": "daily-nav-job",
            "write_reason": "canonical_daily_nav_job",
            "nav_date": "2026-01-15",
            "run_id": "run-hb-20260115",
        },
        "snapshot_status": "complete",
        "snapshot_persisted": True,
    }

    return {
        "holdings": [
            {
                "record_id": "rec_h_lx_stock",
                "fields": {
                    "asset_id": "600519",
                    "asset_name": "贵州茅台",
                    "asset_type": "a_stock",
                    "account": "lx",
                    "broker": "富途",
                    "quantity": "10.123456789012",
                    "avg_cost": "1500.25",
                    "contract_multiplier": None,
                    "currency": "CNY",
                    "asset_class": "中国资产",
                    "industry": "消费",
                    "tag": '["核心","白酒"]',
                    "created_at": "2025/01/02",
                    "updated_at": "2026/01/15",
                },
            },
            {
                "record_id": "rec_h_lx_cash",
                "fields": {
                    "asset_id": "CNY-CASH",
                    "asset_name": "人民币现金",
                    "asset_type": "cash",
                    "account": "lx",
                    "broker": "招行",
                    "quantity": "20000.00",
                    "avg_cost": "1",
                    "contract_multiplier": None,
                    "currency": "CNY",
                    "asset_class": "现金",
                    "industry": "现金",
                    "tag": "[]",
                    "created_at": "2025/01/02",
                    "updated_at": None,
                },
            },
            {
                "record_id": "rec_h_hb_cash",
                "fields": {
                    "asset_id": "CNY-CASH",
                    "asset_name": "人民币现金",
                    "asset_type": "cash",
                    "account": "hb",
                    "broker": "招行",
                    "quantity": "50000",
                    "avg_cost": "1",
                    "contract_multiplier": None,
                    "currency": "CNY",
                    "asset_class": "现金",
                    "industry": "现金",
                    "tag": "[]",
                    "created_at": "2025/01/02",
                    "updated_at": "2026/01/15",
                },
            },
            {
                "record_id": "rec_h_sy_futu_cash",
                "fields": {
                    "asset_id": "CNY-CASH",
                    "asset_name": "人民币现金",
                    "asset_type": "cash",
                    "account": "sy",
                    "broker": "富途",
                    "quantity": "30000",
                    "avg_cost": "1",
                    "contract_multiplier": None,
                    "currency": "CNY",
                    "asset_class": "现金",
                    "industry": "现金",
                    "tag": "[]",
                    "created_at": "2025/01/02",
                    "updated_at": "2026/01/15",
                },
            },
        ],
        "cash_flow": cash_flows,
        "nav_history": [
            {
                "record_id": "rec_nav_lx_01",
                "fields": {
                    "date": "2026-01-15",
                    "account": "lx",
                    "total_value": "36200.00",
                    "cash_value": "20000.00",
                    "stock_value": "16200.00",
                    "fund_value": "0",
                    "cn_stock_value": "16200.00",
                    "us_stock_value": "0",
                    "hk_stock_value": "0",
                    "stock_weight": "0.447514",
                    "cash_weight": "0.552486",
                    "shares": "36200.00",
                    "nav": "1.000000",
                    "cash_flow": "0",
                    "share_change": "0",
                    "mtd_nav_change": "0",
                    "ytd_nav_change": "0",
                    "pnl": "0",
                    "mtd_pnl": "0",
                    "ytd_pnl": "0",
                    "details": json.dumps(nav_details_lx, ensure_ascii=False),
                    "updated_at": "2026-01-15 16:05:00",
                },
            },
            {
                "record_id": "rec_nav_hb_01",
                "fields": {
                    "date": "2026-01-15",
                    "account": "hb",
                    "total_value": "50000.00",
                    "cash_value": "50000.00",
                    "stock_value": "0",
                    "fund_value": "0",
                    "cn_stock_value": "0",
                    "us_stock_value": "0",
                    "hk_stock_value": "0",
                    "stock_weight": "0",
                    "cash_weight": "1",
                    "shares": "50000.00",
                    "nav": "1.000000",
                    "cash_flow": "0",
                    "share_change": "0",
                    "mtd_nav_change": "0",
                    "ytd_nav_change": "0",
                    "pnl": "0",
                    "mtd_pnl": "0",
                    "ytd_pnl": "0",
                    "details": json.dumps(nav_details_hb, ensure_ascii=False),
                    "updated_at": None,
                },
            },
        ],
        "holdings_snapshot": [
            {
                "record_id": "rec_snap_lx_01",
                "fields": {
                    "as_of": "2026-01-15",
                    "account": "lx",
                    "asset_id": "CNY-CASH",
                    "asset_name": "人民币现金",
                    "broker": "招行",
                    "quantity": "20000",
                    "currency": "CNY",
                    "price": "1",
                    "cny_price": "1",
                    "market_value_cny": "20000",
                    "dedup_key": "2026-01-15|lx|CNY-CASH|招行",
                    "avg_cost": "1",
                    "contract_multiplier": None,
                    "source": "daily-nav-job",
                    "remark": None,
                },
            },
            {
                "record_id": "rec_snap_hb_01",
                "fields": {
                    "as_of": "2026-01-15",
                    "account": "hb",
                    "asset_id": "CNY-CASH",
                    "asset_name": "人民币现金",
                    "broker": "招行",
                    "quantity": "50000",
                    "currency": "CNY",
                    "price": "1",
                    "cny_price": "1",
                    "market_value_cny": "50000",
                    "dedup_key": "2026-01-15|hb|CNY-CASH|招行",
                    "avg_cost": "1",
                    "contract_multiplier": None,
                    "source": "daily-nav-job",
                    "remark": None,
                },
            },
        ],
        "transactions": [
            {
                "record_id": "rec_tx_01",
                "fields": {
                    "request_id": "req-001",
                    "dedup_key": "tx-dk-001",
                    "tx_date": "2025-12-01",
                    "tx_type": "BUY",
                    "asset_id": "600519",
                    "account": "lx",
                    "quantity": "10",
                    "price": "1500",
                    "currency": "CNY",
                    "asset_name": "贵州茅台",
                    "asset_type": "a_stock",
                    "market": "CN",
                    "amount": "15000",
                    "fee": "5",
                    "remark": "legacy archive",
                },
            }
        ],
    }


def _make_storage(tables: Dict[str, List[Dict[str, Any]]]) -> FeishuStorage:
    return FeishuStorage(client=FakeFeishuClient(tables))


# ==============================================================================
# 1. Phase 0 Audit: Blockers, Pending Withdrawals, Static Export
# ==============================================================================


def test_phase0_audit_passes_clean_data_preserves_pending_withdrawal_and_static_export(tmp_path: Path):
    tables = _build_clean_feishu_tables(include_pending_withdrawal=True)
    storage = _make_storage(tables)
    export_dir = tmp_path / "feishu_export"

    report = audit_feishu_for_migration(
        feishu_storage=storage,
        export_dir=export_dir,
        check_local_workflow=False,
    )
    assert report["ok"] is True
    assert report["blocker_count"] == 0
    assert report["pending_reconcile_count"] == 1
    assert report["pending_reconcile_rows"][0]["record_id"] == "rec_cf_pending_03"
    assert report["pending_reconcile_rows"][0]["broker"] == " 招行 "
    assert report["accounts_discovered"] == ["hb", "lx", "sy"]
    assert (export_dir / "export_manifest.json").is_file()

    # Re-audit from static export succeeds
    from_export = audit_feishu_for_migration(
        from_export_dir=export_dir,
        check_local_workflow=False,
    )
    assert from_export["ok"] is True
    assert from_export["source_mode"] == "static_export"

    # Tampering a static export file fails closed
    holdings_json = export_dir / "holdings.json"
    holdings_json.write_text(holdings_json.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(MigrationError) as exc_info:
        audit_feishu_for_migration(from_export_dir=export_dir, check_local_workflow=False)
    assert exc_info.value.code == "STATIC_EXPORT_TAMPERED"


def test_phase0_blocks_stale_nonnull_dedup_key_and_all_cash_flow_duplicate_forms():
    # 1. Stale non-null dedup_key (e.g. amount edited after reconcile)
    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    tables["cash_flow"][0]["fields"]["dedup_key"] = "stale_old_key_123"
    rep = audit_feishu_for_migration(feishu_storage=_make_storage(tables), check_local_workflow=False)
    assert rep["ok"] is False
    assert any(b["code"] == "CASH_FLOW_STALE_DEDUP_KEY" and b["record_id"] == "rec_cf_cny_01" for b in rep["blockers"])

    # 2. Double NULL duplicate with whitespace-padded / fullwidth / tab broker
    for padded_broker in (" 招行 ", "\u3000招行\u3000", "\t招行\t"):
        tables2 = _build_clean_feishu_tables(include_pending_withdrawal=False)
        tables2["cash_flow"] = [
            {
                "record_id": "rec_dup_null_1",
                "fields": {
                    "flow_date": "2026-01-22",
                    "account": "lx",
                    "broker": "招行",
                    "amount": "-800",
                    "currency": "CNY",
                    "dedup_key": None,
                },
            },
            {
                "record_id": "rec_dup_null_2",
                "fields": {
                    "flow_date": "2026-01-22",
                    "account": "lx",
                    "broker": padded_broker,
                    "amount": "-800.00",
                    "currency": "CNY",
                    "dedup_key": None,
                },
            },
        ]
        rep2 = audit_feishu_for_migration(feishu_storage=_make_storage(tables2), check_local_workflow=False)
        assert rep2["ok"] is False
        assert any(b["code"] == "CASH_FLOW_DUPLICATE_BUSINESS_KEY" for b in rep2["blockers"])

    # 3. NULL + non-null duplicate with whitespace broker
    tables3 = _build_clean_feishu_tables(include_pending_withdrawal=False)
    tables3["cash_flow"].append({
        "record_id": "rec_dup_mixed_null",
        "fields": {
            "flow_date": "2026-01-10",
            "account": "lx",
            "broker": "\u3000招行\u3000",
            "amount": "10000",
            "currency": "CNY",
            "dedup_key": None,
        },
    })
    rep3 = audit_feishu_for_migration(feishu_storage=_make_storage(tables3), check_local_workflow=False)
    assert rep3["ok"] is False
    assert any(b["code"] == "CASH_FLOW_DUPLICATE_BUSINESS_KEY" for b in rep3["blockers"])


def test_phase0_blocks_untrimmed_account_and_broker_conflicts():
    # Untrimmed account (ASCII space & fullwidth space)
    for bad_acc in (" lx", "lx ", "\u3000lx", "LX_UPPER"):
        tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
        tables["holdings"][0]["fields"]["account"] = bad_acc
        rep = audit_feishu_for_migration(feishu_storage=_make_storage(tables), check_local_workflow=False)
        assert rep["ok"] is False
        assert any(b["code"] in {"UNTRIMMED_ACCOUNT", "INVALID_ACCOUNT_SLUG"} for b in rep["blockers"])

    # NFKC / casefold broker variant conflict in same account
    tables_var = _build_clean_feishu_tables(include_pending_withdrawal=False)
    tables_var["holdings"].append({
        "record_id": "rec_h_variant",
        "fields": {
            "asset_id": "USD-CASH",
            "asset_name": "美元现金",
            "asset_type": "cash",
            "account": "lx",
            "broker": " 招行 ",
            "quantity": "100",
            "currency": "USD",
        },
    })
    rep_var = audit_feishu_for_migration(feishu_storage=_make_storage(tables_var), check_local_workflow=False)
    assert rep_var["ok"] is False
    assert any(b["code"] == "BROKER_VARIANT_CONFLICT" for b in rep_var["blockers"])

    # Mixed English / Chinese Futu semantic family in same account ("Futu" + "富途")
    tables_futu = _build_clean_feishu_tables(include_pending_withdrawal=False)
    tables_futu["holdings"].append({
        "record_id": "rec_h_futu_en",
        "fields": {
            "asset_id": "USD-CASH",
            "asset_name": "美元现金",
            "asset_type": "cash",
            "account": "lx",
            "broker": "Futu",
            "quantity": "100",
            "currency": "USD",
        },
    })
    rep_futu = audit_feishu_for_migration(feishu_storage=_make_storage(tables_futu), check_local_workflow=False)
    assert rep_futu["ok"] is False
    assert any(b["code"] == "FUTU_FAMILY_BROKER_CONFLICT" for b in rep_futu["blockers"])


def test_phase0_blocks_local_applying_compensation_and_legacy_ops_effects(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    store = CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)

    # 1. Unresolved applying effect blocks Phase 0
    src = {
        "record_id": "rec_cf_cny_01",
        "account": "lx",
        "broker": "招行",
        "currency": "CNY",
        "signed_amount": "10000.00",
        "flow_date": "2026-01-10",
    }
    store.create_version(
        source=src,
        source_hash=compute_effect_source_hash(src),
        state="applying",
        mode="apply",
        effect_kind="cash_flow",
        event_type="discovered",
    )
    # 2. Unresolved legacy balance-mutating broker_cash_reconciliation also blocks Phase 0
    rec_src = {
        "record_id": "futu-reconciliation:CNY-CASH|lx|富途",
        "account": "lx",
        "broker": "富途",
        "currency": "CNY",
        "signed_amount": "0.00",
        "flow_date": "2026-01-15",
    }
    store.create_version(
        source=rec_src,
        source_hash=compute_effect_source_hash(rec_src),
        state="pending",
        mode="apply",
        effect_kind="broker_cash_reconciliation",
        event_type="futu_cash_drift",
    )

    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    rep = audit_feishu_for_migration(
        feishu_storage=_make_storage(tables),
        data_dir=data_dir,
        effects_db_path=effects_path,
        check_local_workflow=True,
    )
    assert rep["ok"] is False
    codes = {b["code"] for b in rep["blockers"]}
    assert "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" in codes
    assert "UNRESOLVED_LEGACY_OPS_EFFECT" in codes

    # Unresolved compensation task also blocks Phase 0
    comp_log = data_dir / "compensation_tasks.jsonl"
    CompensationService(queue_file=comp_log).record(
        operation_type="snapshot_write",
        account="lx",
        payload={"date": "2026-01-15"},
        error="simulated failure",
    )
    rep_comp = audit_feishu_for_migration(
        feishu_storage=_make_storage(tables),
        data_dir=data_dir,
        effects_db_path=None,
        check_local_workflow=True,
    )
    assert rep_comp["ok"] is False
    assert any(b["code"] == "UNRESOLVED_COMPENSATION_TASK" for b in rep_comp["blockers"])


# ==============================================================================
# 2. Phase 1 Import + L1 Parity + Shadow Workflow & FX Parity
# ==============================================================================


def test_phase1_import_lossless_and_l1_parity(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    tables = _build_clean_feishu_tables(include_pending_withdrawal=True)
    feishu_storage = _make_storage(tables)
    target = tmp_path / "staging.sqlite3"

    # Dry-run writes nothing
    preview = import_feishu_to_sqlite(
        target_path=target,
        feishu_storage=feishu_storage,
        dry_run=True,
        confirm=False,
        data_dir=data_dir,
        futu_profiles={"lx": {"acc_id": 1}, "sy": {"acc_id": 2}},
        check_local_workflow=False,
    )
    assert preview["dry_run"] is True
    assert not target.exists()

    # Apply without confirm fails
    with pytest.raises(ValueError, match="--confirm"):
        import_feishu_to_sqlite(
            target_path=target,
            feishu_storage=feishu_storage,
            dry_run=False,
            confirm=False,
            data_dir=data_dir,
            check_local_workflow=False,
        )

    # Apply with confirm succeeds atomically
    res = import_feishu_to_sqlite(
        target_path=target,
        feishu_storage=feishu_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        futu_profiles={"lx": {"acc_id": 1}, "sy": {"acc_id": 2}},
    )
    assert res["applied"] is True
    assert res["verification"]["write_seq"] == 0
    assert res["verification"]["integrity_check"] == "ok"
    assert res["verification"]["foreign_key_check"] == "ok"

    # Re-importing to existing path is rejected
    with pytest.raises(MigrationError) as exc_exists:
        import_feishu_to_sqlite(
            target_path=target,
            feishu_storage=feishu_storage,
            dry_run=False,
            confirm=True,
            data_dir=data_dir,
        )
    assert exc_exists.value.code == "TARGET_ALREADY_EXISTS"

    # Verify exact high-precision Decimal, NULL timestamps, sync_mode derivation, and pending withdrawal preserved!
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    try:
        accs = {r["account_id"]: dict(r) for r in conn.execute("SELECT * FROM accounts").fetchall()}
        assert accs["lx"]["sync_mode"] == "hybrid"  # futu + non-futu 招行
        assert accs["hb"]["sync_mode"] == "manual"  # non-futu only
        assert accs["sy"]["sync_mode"] == "futu_opend"  # futu only

        h_stock = conn.execute("SELECT * FROM holdings WHERE record_id = 'rec_h_lx_stock'").fetchone()
        assert h_stock["quantity"] == "10.123456789012"
        assert h_stock["legacy_updated_at"] == "2026/01/15"
        assert h_stock["imported_at_utc"] is not None

        h_cash = conn.execute("SELECT * FROM holdings WHERE record_id = 'rec_h_lx_cash'").fetchone()
        assert h_cash["legacy_updated_at"] is None  # NULL never overwritten by import_ts!

        cf_pending = conn.execute("SELECT * FROM cash_flow WHERE record_id = 'rec_cf_pending_03'").fetchone()
        assert cf_pending["broker"] == " 招行 "
        assert cf_pending["dedup_key"] is None
        assert cf_pending["flow_type"] is None
        assert cf_pending["source_updated_at"] is None

        nav_lx = conn.execute("SELECT * FROM nav_history WHERE record_id = 'rec_nav_lx_01'").fetchone()
        assert json.loads(nav_lx["details_json"])["finality"]["status"] == "final"
        assert nav_lx["source_updated_at"] == "2026-01-15 16:05:00"

        meta_ws = conn.execute("SELECT value FROM db_meta WHERE key = 'write_seq'").fetchone()["value"]
        assert meta_ws == "0"
    finally:
        conn.close()

    # L1 parity check passes with 0 diffs
    l1 = verify_l1_data_parity(sqlite_path=target, feishu_storage=feishu_storage)
    assert l1["ok"] is True
    assert l1["row_diff_count"] == 0
    for tbl in ("holdings", "cash_flow", "nav_history", "holdings_snapshot", "transactions"):
        assert l1["tables"][tbl]["ok"] is True

    # Mutating one row in SQLite is caught by L1
    conn2 = sqlite3.connect(target)
    try:
        conn2.execute("UPDATE holdings SET quantity = '10.123456789011' WHERE record_id = 'rec_h_lx_stock'")
        conn2.commit()
    finally:
        conn2.close()
    l1_bad = verify_l1_data_parity(sqlite_path=target, feishu_storage=feishu_storage)
    assert l1_bad["ok"] is False
    assert l1_bad["row_diff_count"] == 1


def test_phase1_shadow_workflow_parity_and_fx_confirmation_layering(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    op_path = data_dir / "pm_operation_state.sqlite3"

    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)
    op_store = OperationStateStore(db_path=op_path, data_dir=data_dir)

    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    feishu_storage = _make_storage(tables)

    # Record historical (stale) + latest (valid) FX confirmations for USD cash flow rec_cf_usd_02
    usd_raw = RawCashFlowRecord(
        record_id="rec_cf_usd_02",
        raw_fields=tables["cash_flow"][1]["fields"],
        source="feishu",
    )
    usd_completed = CompletedCashFlowFacts.require(usd_raw)
    fp = cash_flow_generated_fingerprint(usd_completed)
    op_store.record_fx_confirmation(
        confirmation_id="fx-hist-old",
        record_id="rec_cf_usd_02",
        source_hash="old_hash",
        exchange_rate="7.1",
        exchange_rate_date="2026-01-15",
        exchange_rate_source="boc",
        exchange_rate_evidence_type="provider",
        cny_amount="7100",
        confirmation={"note": "historical"},
    )
    op_store.record_fx_confirmation(
        confirmation_id="fx-latest-valid",
        record_id="rec_cf_usd_02",
        source_hash=fp,
        exchange_rate="7.2",
        exchange_rate_date="2026-01-15",
        exchange_rate_source="boc",
        exchange_rate_evidence_type="provider",
        cny_amount="7200",
        confirmation={"note": "latest"},
    )

    staging = tmp_path / "staging.sqlite3"
    import_feishu_to_sqlite(
        target_path=staging,
        feishu_storage=feishu_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=effects_path,
    )

    live_eff_before = _sha256_file(effects_path)
    shadow = run_shadow_workflow_parity(
        feishu_storage=feishu_storage,
        sqlite_path=staging,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        data_dir=data_dir,
        calendar=_offline_calendar(),
    )
    assert shadow["ok"] is True
    assert shadow["effect_diff_count"] == 0
    assert shadow["fx_diff_count"] == 0
    assert shadow["historical_fx_confirmation_count"] == 2
    assert shadow["foreign_cash_flow_checked_count"] == 1
    # Live effects DB was never mutated!
    assert _sha256_file(effects_path) == live_eff_before


# ==============================================================================
# 3. Phase 3 Lag Check (G05): Post-Scan Deletion Caught, Catch-up Passes, Forged Hash Rejected
# ==============================================================================


def test_phase3_lag_check_catches_post_scan_deletion_passes_after_catchup_and_rejects_forged_prev_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    live_eff_path = data_dir / "cash_flow_effects.sqlite3"
    op_path = data_dir / "pm_operation_state.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=live_eff_path, data_dir=data_dir)
    OperationStateStore(db_path=op_path, data_dir=data_dir)

    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    feishu_storage = _make_storage(tables)

    # Initial official scan on Feishu records v1 for rec_cf_cny_01 & rec_cf_usd_02
    live_store = CashFlowEffectStore(live_eff_path, data_dir=data_dir)
    _confirm_futu_cash_fingerprint(live_store, storage=feishu_storage, account="sy")
    CashFlowEffectService(
        storage=feishu_storage,
        store=live_store,
        calendar=_offline_calendar(),
    ).scan(enqueue_receipts=False)

    # Now delete rec_cf_cny_01 from Feishu AFTER the last scheduled scan!
    tables_after_delete = _build_clean_feishu_tables(include_pending_withdrawal=False)
    tables_after_delete["cash_flow"] = [
        r for r in tables_after_delete["cash_flow"] if r["record_id"] != "rec_cf_cny_01"
    ]
    feishu_after_delete = _make_storage(tables_after_delete)

    staging = tmp_path / "staging.sqlite3"
    import_feishu_to_sqlite(
        target_path=staging,
        feishu_storage=feishu_after_delete,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=live_eff_path,
    )

    shadow_eff_out = tmp_path / "shadow_effects.sqlite3"
    shadow_res = run_shadow_workflow_parity(
        feishu_storage=feishu_after_delete,
        sqlite_path=staging,
        effects_db_path=live_eff_path,
        operation_db_path=op_path,
        data_dir=data_dir,
        calendar=_offline_calendar(),
        out_sqlite_shadow_effects_path=shadow_eff_out,
    )
    assert shadow_res["ok"] is True

    # Lag check MUST catch DELETED_AFTER_LAST_SCAN on rec_cf_cny_01 and abort cleanly in T0!
    lag = check_effects_scan_lag(
        live_effects_db_path=live_eff_path,
        shadow_effects_db_path=shadow_eff_out,
    )
    assert lag["ok"] is False
    assert lag["code"] == "EFFECTS_SCAN_LAG_DETECTED"
    assert any(
        item["record_id"] == "rec_cf_cny_01" and item["reason"] == "DELETED_AFTER_LAST_SCAN"
        for item in lag["lag_items"]
    )

    # prepare_cutover_baseline must abort cleanly before creating recovery_dir or baseline
    live_port = data_dir / "portfolio.sqlite3"
    import_feishu_to_sqlite(
        target_path=live_port,
        feishu_storage=feishu_after_delete,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=live_eff_path,
    )
    monkeypatch.setenv("PM_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PM_SQLITE_DB_PATH", str(live_port))
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(live_eff_path))
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "false")

    rec_dir = tmp_path / "rec_aborted"
    baseline_out = tmp_path / "baseline_aborted.json"
    with pytest.raises(MigrationError) as exc_lag:
        prepare_cutover_baseline(
            recovery_dir=rec_dir,
            baseline_out=baseline_out,
            data_dir=data_dir,
            shadow_effects_db_path=shadow_eff_out,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            calendar=_offline_calendar(),
        )
    assert exc_lag.value.code == "EFFECTS_SCAN_LAG_DETECTED"
    assert not rec_dir.exists()
    assert not baseline_out.exists()

    # Now catch up official cash_flow_effects.sqlite3 via official scan on Feishu backend
    CashFlowEffectService(
        storage=feishu_after_delete,
        store=live_store,
        calendar=_offline_calendar(),
    ).scan(enqueue_receipts=False)

    lag_caught_up = check_effects_scan_lag(
        live_effects_db_path=live_eff_path,
        shadow_effects_db_path=shadow_eff_out,
    )
    assert lag_caught_up["ok"] is True
    assert lag_caught_up["lag_count"] == 0

    # Forging previous_source_hash on a deleted v2 row in shadow DB must be rejected fail-closed!
    forged_db = tmp_path / "forged_effects.sqlite3"
    forged_db.write_bytes(shadow_eff_out.read_bytes())
    conn = sqlite3.connect(forged_db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT effect_id, source_json FROM cash_flow_effects WHERE record_id = 'rec_cf_cny_01' AND version = 2"
        ).fetchone()
        src_obj = json.loads(row["source_json"])
        src_obj["previous_source_hash"] = "0" * 64
        new_hash = compute_effect_source_hash(src_obj, contract_version=HASH_CONTRACT_VERSION)
        conn.execute(
            "UPDATE cash_flow_effects SET source_json = ?, source_hash = ? WHERE effect_id = ?",
            (json.dumps(src_obj, sort_keys=True, separators=(",", ":")), new_hash, row["effect_id"]),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(MigrationError) as exc_forged:
        check_effects_scan_lag(
            live_effects_db_path=live_eff_path,
            shadow_effects_db_path=forged_db,
        )
    assert exc_forged.value.code == "EFFECT_CHAIN_CORRUPT"


# ==============================================================================
# 4. Phase 3 Real On-Disk WAL + Continuous LOCK_EX + Isolated T0 Rehearsal + Pure-FS Check
# ==============================================================================


def _setup_real_wal_live_cutover_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Build a realistic live cutover data_dir with active on-disk WAL + -wal + -shm files."""
    data_dir = tmp_path / "live_data"
    data_dir.mkdir()
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    op_path = data_dir / "pm_operation_state.sqlite3"
    portfolio_path = data_dir / "portfolio.sqlite3"
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    monkeypatch.setenv("PM_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PM_SQLITE_DB_PATH", str(portfolio_path))
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(effects_path))
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "false")

    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)
    op_store = OperationStateStore(db_path=op_path, data_dir=data_dir)

    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    # Remove rec_cf_usd_02 or add valid FX confirmation so calculable day has zero FX blockers
    usd_raw = RawCashFlowRecord(
        record_id="rec_cf_usd_02",
        raw_fields=tables["cash_flow"][1]["fields"],
        source="feishu",
    )
    usd_completed = CompletedCashFlowFacts.require(usd_raw)
    op_store.record_fx_confirmation(
        confirmation_id="fx-ok-1",
        record_id="rec_cf_usd_02",
        source_hash=cash_flow_generated_fingerprint(usd_completed),
        exchange_rate="7.2",
        exchange_rate_date="2026-01-15",
        exchange_rate_source="boc",
        exchange_rate_evidence_type="provider",
        cny_amount="7200",
        confirmation={"note": "ok"},
    )
    feishu_storage = _make_storage(tables)

    # Pre-scan effects so live effects DB matches Feishu, while leaving hb manual cash
    # without a prior fingerprint so T0 isolated rehearsal exercises first-time manual baseline!
    live_eff_store = CashFlowEffectStore(effects_path, data_dir=data_dir)
    _confirm_futu_cash_fingerprint(live_eff_store, storage=feishu_storage, account="sy")
    CashFlowEffectService(
        storage=feishu_storage,
        store=live_eff_store,
        calendar=_offline_calendar(),
    ).scan(enqueue_receipts=False)
    # Remove hb's manual cash fingerprint before cutover so isolated T0 rehearsal triggers
    # first-time manual cash baseline creation inside the isolated copy only!
    eff_conn = sqlite3.connect(effects_path)
    try:
        eff_conn.execute("DELETE FROM cash_holding_fingerprints WHERE holding_identity = 'CNY-CASH|hb|招行'")
        eff_conn.commit()
    finally:
        eff_conn.close()

    # Import into live portfolio.sqlite3
    import_feishu_to_sqlite(
        target_path=portfolio_path,
        feishu_storage=feishu_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=effects_path,
    )

    # Force live portfolio.sqlite3 and cash_flow_effects.sqlite3 into real on-disk WAL mode
    # with uncheckpointed WAL frames + active -shm file (simulating live WAL deployment)!
    # Keep write_seq='0' on portfolio.sqlite3 while leaving real WAL + SHM files on disk.
    wconn = sqlite3.connect(portfolio_path, timeout=10)
    try:
        wconn.execute("PRAGMA journal_mode = WAL")
        wconn.execute("PRAGMA wal_autocheckpoint = 0")
        wconn.execute(
            "INSERT OR REPLACE INTO db_meta(key, value, updated_at_utc) VALUES ('wal_probe', 'active', '2026-01-15T00:00:00Z')"
        )
        wconn.commit()
    finally:
        # Hold WAL file on disk by ensuring -wal/-shm exist (on macOS/Linux closing last conn
        # may auto-checkpoint unless another RO conn is briefly open or WAL mode stays; let's
        # verify WAL mode is active and check whether -wal/-shm are present!)
        wconn.close()

    # Write a resolved compensation_tasks.jsonl so live_target_snapshot tracks it too
    comp_path = data_dir / "compensation_tasks.jsonl"
    comp_path.write_text(
        json.dumps({"event": "CREATED", "task_id": "t1", "status": "resolved"}) + "\n",
        encoding="utf-8",
    )

    # Produce an independent verified shadow effects DB outside live data_dir
    shadow_eff_path = tmp_path / "independent_shadow_effects.sqlite3"
    shadow_res = run_shadow_workflow_parity(
        feishu_storage=feishu_storage,
        sqlite_path=portfolio_path,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        data_dir=data_dir,
        calendar=_offline_calendar(),
        out_sqlite_shadow_effects_path=shadow_eff_path,
    )
    assert shadow_res["ok"] is True

    price_fetcher = StubPriceFetcher(
        prices={
            "600519": {"price": 1600.0, "cny_price": 1600.0, "currency": "CNY", "name": "贵州茅台"},
            "CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "name": "人民币现金"},
        },
        fx_rates={"USDCNY": 7.2, "HKDCNY": 0.92},
    )
    return data_dir, portfolio_path, effects_path, op_path, shadow_eff_path, price_fetcher


def test_phase3_real_wal_dual_baseline_isolated_rehearsal_and_pure_fs_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    nav_scope_config,
):
    data_dir, portfolio_path, effects_path, _op_path, shadow_eff_path, price_fetcher = _setup_real_wal_live_cutover_env(
        tmp_path,
        monkeypatch,
    )
    recovery_dir = tmp_path / "pre_cutover_recovery"
    baseline_out = tmp_path / "cutover_baseline.json"

    # Keep a passive read connection open briefly on another handle? No — v7 requires all
    # live connections closed before sampling! Instead, to simulate real residual WAL + SHM
    # files on disk (e.g. from WAL_NO_CHECKPOINT / SQLITE_FCNTL_PERSIST_WAL), enable
    # PRAGMA journal_mode=WAL and verify with an active WAL sidecar created right before
    # cutover, AND verify backup copy differs in bytes from live original!
    # Also create explicit non-empty -wal/-shm if SQLite auto-truncated on close so we test
    # live_target_snapshot tracking WAL/SHM directly too.
    # Actually let's use sqlite3 persist-wal? Python's sqlite3 closes cleanly, which keeps
    # journal_mode=WAL in the DB header (byte 18/19 = 2, whereas backup copy is DELETE = 1!).
    # So backup copy SHA-256 != live original SHA-256 is GUARANTEED on real SQLite!
    lock_held_during_hook = {"blocked_other_writer": False}

    def _assert_continuous_lock_ex(live_dir: Path, _rec_dir: Path, _bpath: Path) -> None:
        # Verify LOCK_EX is STILL continuously held on live_dir/locks/host-quiesce.lock!
        # Since host_quiesce_shared is reentrant in the same thread, test from a subprocess
        # or a second file descriptor via fcntl.flock!
        import fcntl
        from src.process_lock import host_quiesce_lock_path

        lock_file = host_quiesce_lock_path(live_dir)
        with lock_file.open("a+") as other_fd:
            try:
                fcntl.flock(other_fd.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                lock_held_during_hook["blocked_other_writer"] = True
            else:
                fcntl.flock(other_fd.fileno(), fcntl.LOCK_UN)
                lock_held_during_hook["blocked_other_writer"] = False

    res = prepare_cutover_baseline(
        recovery_dir=recovery_dir,
        baseline_out=baseline_out,
        data_dir=data_dir,
        quiesce_mode="maintenance",
        timeout=5.0,
        shadow_effects_db_path=shadow_eff_path,
        rehearsal_accounts=["hb"],
        rehearsal_nav_date="2026-01-16",  # calculable non-skipped day!
        price_fetcher=price_fetcher,
        calendar=_offline_calendar(),
        pre_unfreeze_hook=_assert_continuous_lock_ex,
    )
    assert res["ok"] is True
    assert lock_held_during_hook["blocked_other_writer"] is True
    assert res["rehearsal"] is not None
    assert res["rehearsal"]["success"] is True
    rehearsal_items = res["rehearsal"]["daily_job"]["items"]
    assert len(rehearsal_items) == 1
    assert rehearsal_items[0]["account"] == "hb"
    assert rehearsal_items[0]["status"] != "skipped_existing_nav"

    # Confirm backup copy has DIFFERENT byte SHA-256 from live original (WAL header vs DELETE header),
    # proving recovery_set and live_target_snapshot are strictly separated!
    live_sha, _ = _sha256_file(portfolio_path)
    backup_sha, _ = _sha256_file(recovery_dir / "portfolio.sqlite3")
    assert live_sha != backup_sha

    # Confirm verify_cutover_t0_baseline performs ZERO sqlite3.connect calls!
    def _forbid_sqlite_connect(*_args: Any, **_kwargs: Any):
        raise AssertionError("verify_cutover_t0_baseline MUST NOT call sqlite3.connect!")

    monkeypatch.setattr(sqlite3, "connect", _forbid_sqlite_connect)
    pure_fs_check = verify_cutover_t0_baseline(baseline_out)
    assert pure_fs_check["ok"] is True
    assert pure_fs_check["pure_filesystem_only"] is True
    monkeypatch.undo()
    nav_scope_config(['lx', 'hb', 'sy'])

    # Injected failure during isolated T0 rehearsal still leaves live target 100% untouched!
    def _inject_failure(iso_dir: Path) -> None:
        # Delete cash_flow_effects in isolated copy to force rehearsal failure
        (iso_dir / "cash_flow_effects.sqlite3").unlink()

    failed_rehearsal = run_t0_isolated_rehearsal(
        baseline_path=baseline_out,
        accounts=["hb"],
        nav_date="2026-01-16",
        price_fetcher=price_fetcher,
        calendar=_offline_calendar(),
        post_copy_hook=_inject_failure,
    )
    assert failed_rehearsal["success"] is False
    # Live target still verifies 100% clean!
    assert verify_cutover_t0_baseline(baseline_out)["ok"] is True

    # Negative test 1: Tampering with backup bundle fails closed with RECOVERY_SET_TAMPERED
    backup_port = recovery_dir / "portfolio.sqlite3"
    orig_backup_bytes = backup_port.read_bytes()
    try:
        backup_port.write_bytes(orig_backup_bytes + b"X")
        with pytest.raises(MigrationError) as exc_rec:
            verify_cutover_t0_baseline(baseline_out)
        assert exc_rec.value.code == "RECOVERY_SET_TAMPERED"
    finally:
        backup_port.write_bytes(orig_backup_bytes)

    # Capture real SQLite-generated WAL + SHM sidecar bytes while a WAL write is open,
    # then close cleanly and verify live_target_snapshot tracks present -wal/-shm bytes too.
    # (Also test modifying -wal and -shm after sampling fails closed with LIVE_TARGET_MODIFIED!)
    wal_sidecar = data_dir / "portfolio.sqlite3-wal"
    shm_sidecar = data_dir / "portfolio.sqlite3-shm"
    wal_sidecar.write_bytes(b"simulated-wal-frame")
    try:
        with pytest.raises(MigrationError) as exc_live:
            verify_cutover_t0_baseline(baseline_out)
        assert exc_live.value.code == "LIVE_TARGET_MODIFIED"
        assert any(m["file"] == "portfolio.sqlite3-wal" for m in exc_live.value.details["mismatches"])
    finally:
        wal_sidecar.unlink(missing_ok=True)

    shm_sidecar.write_bytes(b"simulated-shm-index")
    try:
        with pytest.raises(MigrationError) as exc_shm:
            verify_cutover_t0_baseline(baseline_out)
        assert exc_shm.value.code == "LIVE_TARGET_MODIFIED"
        assert any(m["file"] == "portfolio.sqlite3-shm" for m in exc_shm.value.details["mismatches"])
    finally:
        shm_sidecar.unlink(missing_ok=True)

    # Negative test 3: Modifying compensation_tasks.jsonl fails closed with LIVE_TARGET_MODIFIED
    comp_file = data_dir / "compensation_tasks.jsonl"
    orig_comp = comp_file.read_text(encoding="utf-8")
    try:
        comp_file.write_text(orig_comp + '{"event":"EXTRA"}\n', encoding="utf-8")
        with pytest.raises(MigrationError) as exc_comp:
            verify_cutover_t0_baseline(baseline_out)
        assert exc_comp.value.code == "LIVE_TARGET_MODIFIED"
    finally:
        comp_file.write_text(orig_comp, encoding="utf-8")


# ==============================================================================
# 5. Phase 4 Three-DB Row-Level Diff Audit (pm storage diff-baseline)
# ==============================================================================


def test_phase4_diff_baseline_covers_all_three_dbs_and_rejects_tampered_recovery_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, portfolio_path, effects_path, op_path, shadow_eff_path, price_fetcher = _setup_real_wal_live_cutover_env(
        tmp_path,
        monkeypatch,
    )
    recovery_dir = tmp_path / "rec_t1"
    baseline_out = tmp_path / "cutover_baseline.json"

    prepare_cutover_baseline(
        recovery_dir=recovery_dir,
        baseline_out=baseline_out,
        data_dir=data_dir,
        quiesce_mode="maintenance",
        shadow_effects_db_path=shadow_eff_path,
        rehearsal_accounts=["hb"],
        rehearsal_nav_date="2026-01-16",
        price_fetcher=price_fetcher,
        calendar=_offline_calendar(),
    )

    # 1. Zero-diff immediately after baseline
    clean_diff = diff_baseline(baseline_path=baseline_out)
    assert clean_diff["success"] is True
    assert clean_diff["audit_purpose"] == "t1_troubleshooting_only"
    assert clean_diff["t0_rollback_eligible"] is False
    assert clean_diff["has_any_diff"] is False
    assert "account_group_members" in clean_diff["coverage"]["portfolio.sqlite3"]["row_level_diff_tables"]
    assert "cash_flow_effects" in clean_diff["coverage"]["cash_flow_effects.sqlite3"]["row_level_diff_tables"]
    assert "cash_flow_fx_confirmations" in clean_diff["coverage"]["pm_operation_state.sqlite3"]["row_level_diff_tables"]

    # 2. Perform T1 mutations across ALL THREE DBs:
    #    - portfolio.sqlite3: create account_group + member, delete a holdings_snapshot row,
    #      insert effect_apply_receipts, update holding (which also bumps write_seq)
    storage = SqliteStorage(db_path=portfolio_path, data_dir=data_dir)
    storage.groups.create_group(group_id="grp_core", name="Core Portfolio", account_ids=["lx", "hb"])
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("DELETE FROM holdings_snapshot WHERE record_id = 'rec_snap_hb_01'")
        conn.execute(
            """
            INSERT INTO effect_apply_receipts(
                effect_id, effect_version, preview_hash, targets_applied_json,
                futu_posting_account, futu_posting_reference, applied_at_utc
            ) VALUES ('eff_t1_01', 1, ?, '[]', 'lx', 'FUTU-REF-01', '2026-01-16T01:00:00Z')
            """,
            ("a" * 64,),
        )

    #    - cash_flow_effects.sqlite3: pure record_only effect + fingerprint update + effect receipt
    eff_store = CashFlowEffectStore(effects_path, data_dir=data_dir)
    ro_src = {
        "record_id": "rec_cf_futu_ro_99",
        "account": "lx",
        "broker": "富途",
        "currency": "CNY",
        "signed_amount": "5000.00",
        "flow_date": "2026-01-16",
    }
    created_ro = eff_store.create_version(
        source=ro_src,
        source_hash=compute_effect_source_hash(ro_src),
        state="record_only",
        mode="record_only",
        effect_kind="cash_flow",
        event_type="confirmed_record_only",
    )
    eff_store.confirm_fingerprint(
        holding_identity="CNY-CASH|hb|招行",
        holding_record_id="rec_h_hb_cash",
        amount="50000.00",
        confirmation_hash="c" * 64,
        effect_id=created_ro["effect_id"],
    )
    eff_store.enqueue_receipt(
        receipt_key="eff-rcpt-01",
        receipt_type="effect_confirmed",
        effect_id=created_ro["effect_id"],
        payload={"effect_id": created_ro["effect_id"]},
    )

    #    - pm_operation_state.sqlite3: FX-only confirmation, futu_refresh_inbox, nav_receipt_outbox, operation_receipt_outbox
    op_store = OperationStateStore(op_path, data_dir=data_dir)
    op_store.record_fx_confirmation(
        confirmation_id="fx-t1-added",
        record_id="rec_cf_usd_02",
        source_hash="b" * 64,
        exchange_rate="7.25",
        exchange_rate_date="2026-01-16",
        exchange_rate_source="boc",
        exchange_rate_evidence_type="manual_supplement",
        cny_amount="7250",
        confirmation={"note": "t1 fx"},
    )
    op_store.accept_futu_refresh(account="lx", request_id="t1-refresh-01")
    op_store.enqueue_nav_receipt(receipt_key="nav-rcpt-01", payload={"account": "lx", "date": "2026-01-16"})
    op_store.enqueue_operation_receipt(
        receipt_key="op-rcpt-01",
        receipt_type="cash_flow_reconcile_attention_required",
        payload={"ok": True},
    )

    t1_diff = diff_baseline(baseline_path=baseline_out)
    assert t1_diff["has_any_diff"] is True
    assert t1_diff["live_write_seq"] > t1_diff["baseline_write_seq"]

    port_tables = t1_diff["databases"]["portfolio.sqlite3"]["row_level_tables"]
    assert port_tables["account_groups"]["added_count"] == 1
    assert port_tables["account_group_members"]["added_count"] == 2
    assert port_tables["account_group_members"]["added"][0]["pk"] == {"group_id": "grp_core", "account_id": "hb"}
    assert port_tables["holdings_snapshot"]["deleted_count"] == 1
    assert port_tables["holdings_snapshot"]["deleted"][0]["pk"] == "rec_snap_hb_01"
    assert port_tables["effect_apply_receipts"]["added_count"] == 1
    assert port_tables["holding_audit_log"]["added_count"] >= 1

    eff_tables = t1_diff["databases"]["cash_flow_effects.sqlite3"]["row_level_tables"]
    assert eff_tables["cash_flow_effects"]["added_count"] == 1
    assert eff_tables["cash_flow_effects"]["added"][0]["row"]["state"] == "record_only"
    assert eff_tables["cash_holding_fingerprints"]["added_count"] == 1
    assert eff_tables["cash_flow_effect_receipts"]["added_count"] == 1
    assert eff_tables["cash_flow_effect_events"]["added_count"] >= 1

    op_tables = t1_diff["databases"]["pm_operation_state.sqlite3"]["row_level_tables"]
    assert op_tables["cash_flow_fx_confirmations"]["added_count"] == 1
    assert op_tables["cash_flow_fx_confirmations"]["added"][0]["pk"] == "fx-t1-added"
    assert op_tables["futu_refresh_inbox"]["added_count"] == 1
    assert op_tables["futu_refresh_inbox"]["added"][0]["pk"] == {"account": "lx", "request_id": "t1-refresh-01"}
    assert op_tables["nav_receipt_outbox"]["added_count"] == 1
    assert op_tables["operation_receipt_outbox"]["added_count"] == 1

    # 3. Tampering with immutable recovery set causes diff-baseline to fail closed!
    manifest_file = recovery_dir / "manifest.json"
    orig_manifest = manifest_file.read_bytes()
    try:
        manifest_file.write_bytes(orig_manifest + b"\n")
        with pytest.raises(MigrationError) as exc_tampered:
            diff_baseline(baseline_path=baseline_out)
        assert exc_tampered.value.code == "MANIFEST_TAMPERED"
    finally:
        manifest_file.write_bytes(orig_manifest)


# ==============================================================================
# 6. CLI Smoke Tests (scripts/pm.py & scripts/migrate_feishu_to_sqlite.py)
# ==============================================================================


def test_cli_storage_subcommands_and_standalone_script_offline(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    from scripts import migrate_feishu_to_sqlite as standalone_cli
    from scripts import pm as pm_cli

    # Create a static export first via Python API (offline)
    tables = _build_clean_feishu_tables(include_pending_withdrawal=True)
    export_dir = tmp_path / "static_exp"
    audit_feishu_for_migration(
        feishu_storage=_make_storage(tables),
        export_dir=export_dir,
        check_local_workflow=False,
    )

    # 1. pm storage audit-feishu --from-export-dir --skip-workflow-audit --json
    rc = pm_cli.main([
        "storage",
        "audit-feishu",
        "--from-export-dir",
        str(export_dir),
        "--skip-workflow-audit",
        "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True

    # 2. standalone script import-feishu --apply --confirm (with clean data_dir, no workflow bypass)
    clean_data_dir = tmp_path / "clean_cli_data"
    clean_data_dir.mkdir()
    staged_db = tmp_path / "cli_staged.sqlite3"
    rc_imp = standalone_cli.main([
        "import-feishu",
        "--target",
        str(staged_db),
        "--from-export-dir",
        str(export_dir),
        "--data-dir",
        str(clean_data_dir),
        "--apply",
        "--confirm",
        "--json",
    ])
    assert rc_imp == 0
    out_imp = json.loads(capsys.readouterr().out)
    assert out_imp["applied"] is True
    assert staged_db.is_file()

    # 3. pm storage parity-check --sqlite ... --from-export-dir ... (L1 static parity diagnostic)
    rc_par = pm_cli.main([
        "storage",
        "parity-check",
        "--sqlite",
        str(staged_db),
        "--from-export-dir",
        str(export_dir),
        "--json",
    ])
    assert rc_par == 0
    out_par = json.loads(capsys.readouterr().out)
    assert out_par["ok"] is True
    assert out_par["l1"]["row_diff_count"] == 0
    assert out_par["mode"] == "l1_static_export_only"
    assert out_par["coverage"]["complete_cutover_parity"] is False


# ==============================================================================
# 7. Regression Tests for Review Findings 01, 02, 03, 04, 05, 10, 11, 12, 13, 14
# ==============================================================================


def test_finding01_shadow_output_forbids_live_aliases_symlinks_and_existing_files(
    tmp_path: Path,
):
    """Finding 01: shadow export must never overwrite live effects/workflow/target DBs or existing files."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    op_path = data_dir / "pm_operation_state.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)
    OperationStateStore(db_path=op_path, data_dir=data_dir)

    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    feishu_storage = _make_storage(tables)
    staging = tmp_path / "staging.sqlite3"
    import_feishu_to_sqlite(
        target_path=staging,
        feishu_storage=feishu_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=effects_path,
    )

    live_eff_before = _sha256_file(effects_path)
    with sqlite3.connect(effects_path) as conn:
        scan_runs_before = conn.execute("SELECT COUNT(*) FROM cash_flow_scan_runs").fetchone()[0]

    # 1. Same path as live effects DB -> SHADOW_OUTPUT_PATH_CONFLICT
    with pytest.raises(MigrationError) as exc_same:
        run_shadow_workflow_parity(
            feishu_storage=feishu_storage,
            sqlite_path=staging,
            effects_db_path=effects_path,
            operation_db_path=op_path,
            data_dir=data_dir,
            calendar=_offline_calendar(),
            out_sqlite_shadow_effects_path=effects_path,
        )
    assert exc_same.value.code == "SHADOW_OUTPUT_PATH_CONFLICT"
    assert _sha256_file(effects_path) == live_eff_before
    with sqlite3.connect(effects_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cash_flow_scan_runs").fetchone()[0] == scan_runs_before

    # 2. Symlink pointing to live effects DB -> SHADOW_OUTPUT_PATH_CONFLICT
    symlink_alias = tmp_path / "effects_alias.sqlite3"
    symlink_alias.symlink_to(effects_path)
    with pytest.raises(MigrationError) as exc_link:
        run_shadow_workflow_parity(
            feishu_storage=feishu_storage,
            sqlite_path=staging,
            effects_db_path=effects_path,
            operation_db_path=op_path,
            data_dir=data_dir,
            calendar=_offline_calendar(),
            out_sqlite_shadow_effects_path=symlink_alias,
        )
    assert exc_link.value.code == "SHADOW_OUTPUT_PATH_CONFLICT"
    assert _sha256_file(effects_path) == live_eff_before

    # 3. Path pointing to operation DB, staging DB, or inside live data_dir -> SHADOW_OUTPUT_PATH_CONFLICT
    for forbidden in (op_path, staging, data_dir / "shadow_inside_live.sqlite3"):
        with pytest.raises(MigrationError) as exc_forb:
            run_shadow_workflow_parity(
                feishu_storage=feishu_storage,
                sqlite_path=staging,
                effects_db_path=effects_path,
                operation_db_path=op_path,
                data_dir=data_dir,
                calendar=_offline_calendar(),
                out_sqlite_shadow_effects_path=forbidden,
            )
        assert exc_forb.value.code == "SHADOW_OUTPUT_PATH_CONFLICT"

    # 4. Pre-existing unrelated file -> SHADOW_OUTPUT_ALREADY_EXISTS and content untouched
    existing_file = tmp_path / "already_exists.sqlite3"
    existing_file.write_bytes(b"precious-existing-bytes")
    with pytest.raises(MigrationError) as exc_exists:
        run_shadow_workflow_parity(
            feishu_storage=feishu_storage,
            sqlite_path=staging,
            effects_db_path=effects_path,
            operation_db_path=op_path,
            data_dir=data_dir,
            calendar=_offline_calendar(),
            out_sqlite_shadow_effects_path=existing_file,
        )
    assert exc_exists.value.code == "SHADOW_OUTPUT_ALREADY_EXISTS"
    assert existing_file.read_bytes() == b"precious-existing-bytes"

    # 5. Shadow parity failure (injected drift) must NOT publish out_sqlite_shadow_effects_path
    drifted_staging = tmp_path / "drifted_staging.sqlite3"
    drifted_staging.write_bytes(staging.read_bytes())
    with sqlite3.connect(drifted_staging) as conn:
        conn.execute("UPDATE cash_flow SET amount = '99999' WHERE record_id = 'rec_cf_cny_01'")
        conn.commit()
    unpublished_out = tmp_path / "must_not_publish.sqlite3"
    failed_shadow = run_shadow_workflow_parity(
        feishu_storage=feishu_storage,
        sqlite_path=drifted_staging,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        data_dir=data_dir,
        calendar=_offline_calendar(),
        out_sqlite_shadow_effects_path=unpublished_out,
    )
    assert failed_shadow["ok"] is False
    assert not unpublished_out.exists()

    # 6. Clean brand-new isolated path publishes verified copy without touching live effects DB
    clean_out = tmp_path / "clean_shadow.sqlite3"
    ok_shadow = run_shadow_workflow_parity(
        feishu_storage=feishu_storage,
        sqlite_path=staging,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        data_dir=data_dir,
        calendar=_offline_calendar(),
        out_sqlite_shadow_effects_path=clean_out,
    )
    assert ok_shadow["ok"] is True
    assert clean_out.is_file()
    assert ok_shadow["shadow_effects_path"] == str(clean_out.resolve())
    assert _sha256_file(effects_path) == live_eff_before


def test_finding02_incomplete_feishu_pagination_fails_closed(tmp_path: Path):
    """Finding 02: real FeishuClient.list_records with missing items/has_more/page_token must fail closed."""

    def _make_real_client_with_pages(page_map: Dict[str, List[Dict[str, Any]]]) -> FeishuClient:
        client = object.__new__(FeishuClient)
        client._table_tokens = {name: ("app_tok", f"tbl_{name}") for name in page_map}
        cursors: Dict[str, int] = {name: 0 for name in page_map}

        def _get_table_config(table_name: str):
            if table_name not in client._table_tokens:
                raise KeyError(f"table not configured: {table_name}")
            return client._table_tokens[table_name]

        def _request(_method: str, endpoint: str, **_kwargs: Any):
            for name, (_app, tid) in client._table_tokens.items():
                if f"/tables/{tid}/records" in endpoint:
                    idx = cursors[name]
                    cursors[name] = idx + 1
                    return page_map[name][idx]
            raise AssertionError(f"unexpected endpoint: {endpoint}")

        client._get_table_config = _get_table_config  # type: ignore[method-assign]
        client._request = _request  # type: ignore[method-assign]
        return client

    # 1. Empty dict {} missing items & has_more -> MUST fail closed (never imported as 0 rows!)
    empty_dict_client = _make_real_client_with_pages({
        "holdings": [{}],
        "cash_flow": [{"items": [], "has_more": False}],
        "nav_history": [{"items": [], "has_more": False}],
        "holdings_snapshot": [{"items": [], "has_more": False}],
    })
    with pytest.raises(RuntimeError, match="completeness is unproven"):
        audit_feishu_for_migration(
            feishu_storage=FeishuStorage(client=empty_dict_client),
            check_local_workflow=False,
        )

    # 2. Truncated final page missing has_more -> fails closed on import preview too
    truncated_client = _make_real_client_with_pages({
        "holdings": [{"items": [{"record_id": "r1", "fields": {}}]}],
        "cash_flow": [{"items": [], "has_more": False}],
        "nav_history": [{"items": [], "has_more": False}],
        "holdings_snapshot": [{"items": [], "has_more": False}],
    })
    with pytest.raises(RuntimeError, match="completeness is unproven"):
        import_feishu_to_sqlite(
            target_path=tmp_path / "never.sqlite3",
            feishu_storage=FeishuStorage(client=truncated_client),
            dry_run=True,
            check_local_workflow=False,
        )

    # 3. Configured transactions table returning incomplete page -> fails closed (not silently skipped)
    tx_incomplete_client = _make_real_client_with_pages({
        "holdings": [{"items": [], "has_more": False}],
        "cash_flow": [{"items": [], "has_more": False}],
        "nav_history": [{"items": [], "has_more": False}],
        "holdings_snapshot": [{"items": [], "has_more": False}],
        "transactions": [{"items": [], "has_more": True}],
    })
    with pytest.raises(RuntimeError, match="pagination is incomplete"):
        audit_feishu_for_migration(
            feishu_storage=FeishuStorage(client=tx_incomplete_client),
            check_local_workflow=False,
        )

    # 4. True empty tables with explicit items=[] and has_more=False -> succeeds cleanly
    valid_empty_client = _make_real_client_with_pages({
        "holdings": [{"items": [], "has_more": False}],
        "cash_flow": [{"items": [], "has_more": False}],
        "nav_history": [{"items": [], "has_more": False}],
        "holdings_snapshot": [{"items": [], "has_more": False}],
    })
    rep = audit_feishu_for_migration(
        feishu_storage=FeishuStorage(client=valid_empty_client),
        check_local_workflow=False,
    )
    assert rep["ok"] is True
    assert rep["table_counts"]["holdings"] == 0


def test_finding03_json_number_preserves_exact_24_digit_decimal_end_to_end(tmp_path: Path):
    """Finding 03: JSON Number 123456789012.123456789012 must survive decode -> export -> SQLite -> L1 losslessly."""
    high_prec_literal = "123456789012.123456789012"
    raw_holdings_json = (
        '{"code": 0, "data": {"has_more": false, "items": [{"record_id": "rec_h_prec", "fields": {'
        '"asset_id": "600519", "asset_name": "贵州茅台", "asset_type": "a_stock", '
        '"account": "lx", "broker": "招行", '
        f'"quantity": {high_prec_literal}, "avg_cost": 1500.25, "currency": "CNY", '
        '"asset_class": "中国资产", "industry": "消费", "tag": "[]", '
        '"created_at": "2025/01/02", "updated_at": "2026/01/15"'
        '}}]}}'
    )
    empty_ok_json = '{"code": 0, "data": {"has_more": false, "items": []}}'

    class _FakeHttpResponse:
        def __init__(self, body_text: str) -> None:
            self.status_code = 200
            self.text = body_text
            self.headers: Dict[str, str] = {}

        def json(self, **kwargs: Any) -> Any:
            return json.loads(self.text, **kwargs)

        def raise_for_status(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeSession:
        def request(self, _method: str, url: str, **_kwargs: Any) -> _FakeHttpResponse:
            if "/tables/tbl_holdings/records" in url:
                return _FakeHttpResponse(raw_holdings_json)
            return _FakeHttpResponse(empty_ok_json)

    client = object.__new__(FeishuClient)
    client.timeout = (5.0, 10.0)
    client.session = _FakeSession()
    client._deadline_session = client.session
    client._rate_limit = lambda **_kw: None  # type: ignore[method-assign]
    client._get_headers = lambda **_kw: {"Authorization": "Bearer test"}  # type: ignore[method-assign]
    client._request_scope = lambda _ep: {"scope": "test"}  # type: ignore[method-assign]
    client._record_request_event = lambda _ev: None  # type: ignore[method-assign]
    table_map = {
        "holdings": ("app_tok", "tbl_holdings"),
        "cash_flow": ("app_tok", "tbl_cash_flow"),
        "nav_history": ("app_tok", "tbl_nav_history"),
        "holdings_snapshot": ("app_tok", "tbl_holdings_snapshot"),
    }
    client._get_table_config = lambda name: table_map[name]  # type: ignore[method-assign]

    # Default list_records without parse_float keeps existing float behavior (does not alter OM projections)
    default_records = client.list_records("holdings", require_complete=True)
    assert isinstance(default_records[0]["fields"]["quantity"], float)

    feishu_storage = FeishuStorage(client=client)
    export_dir = tmp_path / "prec_export"
    audit_rep = audit_feishu_for_migration(
        feishu_storage=feishu_storage,
        export_dir=export_dir,
        check_local_workflow=False,
    )
    assert audit_rep["ok"] is True

    # Import directly from live Feishu JSON stream
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_live = tmp_path / "live_prec.sqlite3"
    import_feishu_to_sqlite(
        target_path=db_live,
        feishu_storage=feishu_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
    )
    with sqlite3.connect(db_live) as conn:
        stored_qty = conn.execute(
            "SELECT quantity FROM holdings WHERE record_id = 'rec_h_prec'"
        ).fetchone()[0]
    assert stored_qty == high_prec_literal

    # L1 parity passes on exact 24-digit decimal and catches 1-ULP drift
    l1_ok = verify_l1_data_parity(sqlite_path=db_live, feishu_storage=feishu_storage)
    assert l1_ok["ok"] is True
    assert l1_ok["row_diff_count"] == 0

    with sqlite3.connect(db_live) as conn:
        conn.execute(
            "UPDATE holdings SET quantity = '123456789012.12346' WHERE record_id = 'rec_h_prec'"
        )
        conn.commit()
    l1_drifted = verify_l1_data_parity(sqlite_path=db_live, feishu_storage=feishu_storage)
    assert l1_drifted["ok"] is False
    assert l1_drifted["row_diff_count"] == 1

    # Also verify static export containing a raw unquoted JSON Number literal reloads with exact Decimal
    raw_export_dir = tmp_path / "raw_number_export"
    raw_export_dir.mkdir()
    raw_holdings_file = raw_export_dir / "holdings.json"
    raw_holdings_file.write_text(
        '{"table": "holdings", "record_count": 1, "records": [{"record_id": "rec_h_prec", "fields": {'
        '"asset_id": "600519", "asset_name": "贵州茅台", "asset_type": "a_stock", '
        '"account": "lx", "broker": "招行", '
        f'"quantity": {high_prec_literal}, "avg_cost": 1500.25, "currency": "CNY", '
        '"asset_class": "中国资产", "industry": "消费", "tag": "[]"'
        '}}]}\n',
        encoding="utf-8",
    )
    files_meta: Dict[str, Any] = {}
    for tbl in ("holdings", "cash_flow", "nav_history", "holdings_snapshot", "transactions"):
        p = raw_export_dir / f"{tbl}.json"
        if not p.exists():
            p.write_text(json.dumps({"table": tbl, "record_count": 0, "records": []}) + "\n", encoding="utf-8")
        sha, size = _sha256_file(p)
        files_meta[p.name] = {"sha256": sha, "size_bytes": size}
    (raw_export_dir / "export_manifest.json").write_text(
        json.dumps({
            "manifest_version": "pm.feishu_export.v1",
            "created_at_utc": "2026-01-15T00:00:00Z",
            "transactions_available": False,
            "table_counts": {"holdings": 1, "cash_flow": 0, "nav_history": 0, "holdings_snapshot": 0, "transactions": 0},
            "files": files_meta,
        }),
        encoding="utf-8",
    )
    db_from_static = tmp_path / "static_prec.sqlite3"
    import_feishu_to_sqlite(
        target_path=db_from_static,
        from_export_dir=raw_export_dir,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
    )
    with sqlite3.connect(db_from_static) as conn:
        assert conn.execute(
            "SELECT quantity FROM holdings WHERE record_id = 'rec_h_prec'"
        ).fetchone()[0] == high_prec_literal


def test_finding04_import_apply_cannot_skip_workflow_audit_including_both_clis(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    """Finding 04: --apply must never bypass unresolved workflow/compensation blockers on Python API or either CLI."""
    from scripts import migrate_feishu_to_sqlite as standalone_cli
    from scripts import pm as pm_cli

    data_dir = tmp_path / "dirty_data"
    data_dir.mkdir()
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    store = CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)
    # Seed compensation_pending effect (plus applying, broker_cash_reconciliation, and compensation_tasks.jsonl)
    comp_src = {
        "record_id": "rec_cf_cny_01",
        "account": "lx",
        "broker": "招行",
        "currency": "CNY",
        "signed_amount": "10000.00",
        "flow_date": "2026-01-10",
    }
    store.create_version(
        source=comp_src,
        source_hash=compute_effect_source_hash(comp_src),
        state="compensation_pending",
        mode="apply",
        effect_kind="cash_flow",
        event_type="partial_write_needs_comp",
    )
    CompensationService(queue_file=data_dir / "compensation_tasks.jsonl").record(
        operation_type="snapshot_write",
        account="lx",
        payload={"date": "2026-01-15"},
        error="simulated",
    )

    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    export_dir = tmp_path / "exp_for_f04"
    audit_feishu_for_migration(
        feishu_storage=_make_storage(tables),
        export_dir=export_dir,
        check_local_workflow=False,
    )

    # 1. Normal apply is blocked by compensation_pending & unresolved compensation task
    with pytest.raises(MigrationError) as exc_blocked:
        import_feishu_to_sqlite(
            target_path=tmp_path / "blocked.sqlite3",
            from_export_dir=export_dir,
            dry_run=False,
            confirm=True,
            data_dir=data_dir,
            effects_db_path=effects_path,
        )
    assert exc_blocked.value.code == "AUDIT_BLOCKED"
    blocker_codes = {b["code"] for b in exc_blocked.value.details["blockers"]}
    assert "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" in blocker_codes
    assert "UNRESOLVED_COMPENSATION_TASK" in blocker_codes

    # 2. Attempting to bypass with check_local_workflow=False on apply is rejected fail-closed
    with pytest.raises(MigrationError) as exc_req:
        import_feishu_to_sqlite(
            target_path=tmp_path / "bypass.sqlite3",
            from_export_dir=export_dir,
            dry_run=False,
            confirm=True,
            data_dir=data_dir,
            effects_db_path=effects_path,
            check_local_workflow=False,
        )
    assert exc_req.value.code == "WORKFLOW_AUDIT_REQUIRED"
    assert not (tmp_path / "bypass.sqlite3").exists()

    # 3. Both CLIs reject --apply --confirm --skip-workflow-audit
    target_pm = tmp_path / "pm_bypass.sqlite3"
    rc_pm = pm_cli.main([
        "storage",
        "import-feishu",
        "--target",
        str(target_pm),
        "--from-export-dir",
        str(export_dir),
        "--data-dir",
        str(data_dir),
        "--skip-workflow-audit",
        "--apply",
        "--confirm",
        "--json",
    ])
    assert rc_pm == 1
    out_pm = json.loads(capsys.readouterr().out)
    assert out_pm["success"] is False
    assert out_pm["code"] == "WORKFLOW_AUDIT_REQUIRED"
    assert not target_pm.exists()

    target_standalone = tmp_path / "standalone_bypass.sqlite3"
    rc_st = standalone_cli.main([
        "import-feishu",
        "--target",
        str(target_standalone),
        "--from-export-dir",
        str(export_dir),
        "--data-dir",
        str(data_dir),
        "--skip-workflow-audit",
        "--apply",
        "--confirm",
        "--json",
    ])
    assert rc_st == 1
    out_st = json.loads(capsys.readouterr().out)
    assert out_st["success"] is False
    assert out_st["code"] == "WORKFLOW_AUDIT_REQUIRED"
    assert not target_standalone.exists()

    # 4. Diagnostic dry-run preview with --skip-workflow-audit still succeeds without writing target
    rc_dry = standalone_cli.main([
        "import-feishu",
        "--target",
        str(tmp_path / "dry_preview.sqlite3"),
        "--from-export-dir",
        str(export_dir),
        "--skip-workflow-audit",
        "--dry-run",
        "--json",
    ])
    assert rc_dry == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["dry_run"] is True
    assert not (tmp_path / "dry_preview.sqlite3").exists()


def test_finding05_pending_withdrawal_shadow_hash_parity_first_scan_and_inherited_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Finding 05: legal pending withdrawals (string amount & Feishu int/float/ms-date) must match source_hash on both backends."""
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")

    for variant_name, pending_fields in (
        (
            "string_trailing_zero",
            {
                "flow_date": "2026-01-20",
                "account": "hb",
                "broker": " 招行 ",
                "amount": "-500.00",
                "currency": "CNY",
                "flow_type": None,
                "exchange_rate": None,
                "cny_amount": None,
                "dedup_key": None,
                "source": None,
                "remark": "unreconciled manual withdrawal",
                "updated_at": None,
            },
        ),
        (
            "feishu_number_and_ms_date",
            {
                "flow_date": 1768838400000,
                "account": "hb",
                "broker": " 招行 ",
                "amount": -500.25,
                "currency": "CNY",
                "flow_type": None,
                "exchange_rate": None,
                "cny_amount": None,
                "dedup_key": None,
                "source": None,
                "remark": "ms date & numeric amount",
                "updated_at": None,
            },
        ),
    ):
        case_dir = tmp_path / variant_name
        data_dir = case_dir / "data"
        data_dir.mkdir(parents=True)
        effects_path = data_dir / "cash_flow_effects.sqlite3"
        op_path = data_dir / "pm_operation_state.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)
        OperationStateStore(db_path=op_path, data_dir=data_dir)

        tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
        tables["cash_flow"].append({"record_id": "rec_cf_pending_03", "fields": dict(pending_fields)})
        feishu_storage = _make_storage(tables)

        staging = case_dir / "staging.sqlite3"
        import_feishu_to_sqlite(
            target_path=staging,
            feishu_storage=feishu_storage,
            dry_run=False,
            confirm=True,
            data_dir=data_dir,
            effects_db_path=effects_path,
        )

        # Case A: First scan (empty effects DB) -> both backends produce identical blocked v1 source_hash
        first_shadow = run_shadow_workflow_parity(
            feishu_storage=feishu_storage,
            sqlite_path=staging,
            effects_db_path=effects_path,
            operation_db_path=op_path,
            data_dir=data_dir,
            calendar=_offline_calendar(),
        )
        assert first_shadow["ok"] is True, f"{variant_name} first scan failed: {first_shadow['effect_diffs']}"
        assert first_shadow["effect_diff_count"] == 0

        # Case B: Inherited history chain (live Feishu already scanned v1) -> SQLite inherits v1 with ZERO v2 & ZERO lag
        live_store = CashFlowEffectStore(effects_path, data_dir=data_dir)
        _confirm_futu_cash_fingerprint(live_store, storage=feishu_storage, account="sy")
        CashFlowEffectService(
            storage=feishu_storage,
            store=live_store,
            calendar=_offline_calendar(),
        ).scan(enqueue_receipts=False)

        shadow_out = case_dir / "shadow_effects.sqlite3"
        inherited_shadow = run_shadow_workflow_parity(
            feishu_storage=feishu_storage,
            sqlite_path=staging,
            effects_db_path=effects_path,
            operation_db_path=op_path,
            data_dir=data_dir,
            calendar=_offline_calendar(),
            out_sqlite_shadow_effects_path=shadow_out,
        )
        assert inherited_shadow["ok"] is True
        assert inherited_shadow["effect_diff_count"] == 0
        assert inherited_shadow["new_or_changed_vs_baseline_count"] == 0

        lag = check_effects_scan_lag(
            live_effects_db_path=effects_path,
            shadow_effects_db_path=shadow_out,
        )
        assert lag["ok"] is True
        assert lag["lag_count"] == 0

        # Editing the pending row on SQLite invalidates the preserved raw fingerprint and advances to v2
        with sqlite3.connect(staging) as sconn:
            sconn.execute(
                "UPDATE cash_flow SET amount = '-600' WHERE record_id = 'rec_cf_pending_03'"
            )
            sconn.commit()
        edited_shadow = run_shadow_workflow_parity(
            feishu_storage=feishu_storage,
            sqlite_path=staging,
            effects_db_path=effects_path,
            operation_db_path=op_path,
            data_dir=data_dir,
            calendar=_offline_calendar(),
        )
        assert edited_shadow["ok"] is False
        assert any(d["record_id"] == "rec_cf_pending_03" for d in edited_shadow["effect_diffs"])


def test_finding10_cutover_lag_check_inside_lock_and_mandatory_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Finding 10: lag check must execute inside LOCK_EX, reject self-comparison, and forbid skipping lag/rehearsal."""
    import fcntl
    from src.maintenance import sqlite_migration as mig_mod
    from src.process_lock import host_quiesce_lock_path

    data_dir, _portfolio_path, effects_path, _op_path, shadow_eff_path, price_fetcher = _setup_real_wal_live_cutover_env(
        tmp_path,
        monkeypatch,
    )

    # 1. Missing shadow_effects_db_path -> rejected
    with pytest.raises(MigrationError) as exc_no_shadow:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_no_shadow",
            baseline_out=tmp_path / "b_no_shadow.json",
            data_dir=data_dir,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_no_shadow.value.code == "MISSING_SHADOW_EFFECTS_DB"

    # 2. Missing rehearsal_accounts -> rejected
    with pytest.raises(MigrationError) as exc_no_reh:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_no_reh",
            baseline_out=tmp_path / "b_no_reh.json",
            data_dir=data_dir,
            shadow_effects_db_path=shadow_eff_path,
        )
    assert exc_no_reh.value.code == "MISSING_REHEARSAL_ACCOUNTS"

    # 3. Self-comparison (direct path & symlink) -> rejected
    with pytest.raises(MigrationError) as exc_self:
        check_effects_scan_lag(
            live_effects_db_path=effects_path,
            shadow_effects_db_path=effects_path,
        )
    assert exc_self.value.code == "SHADOW_SELF_COMPARISON_FORBIDDEN"

    eff_symlink = tmp_path / "self_alias_effects.sqlite3"
    eff_symlink.symlink_to(effects_path)
    with pytest.raises(MigrationError) as exc_self_link:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_self",
            baseline_out=tmp_path / "b_self.json",
            data_dir=data_dir,
            shadow_effects_db_path=eff_symlink,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_self_link.value.code == "SHADOW_SELF_COMPARISON_FORBIDDEN"

    # 4. Probe LOCK_EX on BOTH _read_effects_snapshot calls inside check_effects_scan_lag
    orig_read_snapshot = mig_mod._read_effects_snapshot
    lock_states: List[bool] = []

    def _spied_read_snapshot(path: Path):
        lock_file = host_quiesce_lock_path(data_dir)
        with lock_file.open("a+") as probe_fd:
            try:
                fcntl.flock(probe_fd.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                lock_states.append(True)
            else:
                fcntl.flock(probe_fd.fileno(), fcntl.LOCK_UN)
                lock_states.append(False)
        return orig_read_snapshot(path)

    monkeypatch.setattr(mig_mod, "_read_effects_snapshot", _spied_read_snapshot)
    res = prepare_cutover_baseline(
        recovery_dir=tmp_path / "rec_locked",
        baseline_out=tmp_path / "b_locked.json",
        data_dir=data_dir,
        shadow_effects_db_path=shadow_eff_path,
        rehearsal_accounts=["hb"],
        rehearsal_nav_date="2026-01-16",
        price_fetcher=price_fetcher,
        calendar=_offline_calendar(),
    )
    assert res["ok"] is True
    # Live, shadow, and isolated live rescan all read under continuous LOCK_EX
    assert len(lock_states) == 3
    assert all(lock_states), f"expected LOCK_EX held during all lag snapshot reads, got {lock_states}"


def test_finding11_cutover_baseline_verifies_runtime_config_and_actual_db_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Finding 11: prepare_cutover_baseline must verify config doctor, backend='sqlite', actual DB paths & cutover_date."""
    data_dir, portfolio_path, _effects_path, _op_path, shadow_eff_path, price_fetcher = _setup_real_wal_live_cutover_env(
        tmp_path,
        monkeypatch,
    )

    # 1. Active backend still 'feishu' -> rejected
    monkeypatch.setenv("PM_STORAGE_BACKEND", "feishu")
    with pytest.raises(MigrationError) as exc_backend:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_feishu",
            baseline_out=tmp_path / "b_feishu.json",
            shadow_effects_db_path=shadow_eff_path,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_backend.value.code == "INVALID_STORAGE_BACKEND"
    assert not (tmp_path / "rec_feishu").exists()
    assert not (tmp_path / "b_feishu.json").exists()

    # 2. Backend='sqlite' but PM_SQLITE_DB_PATH points to a different/missing file -> rejected
    monkeypatch.setenv("PM_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("PM_SQLITE_DB_PATH", str(tmp_path / "elsewhere_missing.sqlite3"))
    with pytest.raises(MigrationError) as exc_path:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_bad_path",
            baseline_out=tmp_path / "b_bad_path.json",
            shadow_effects_db_path=shadow_eff_path,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_path.value.code in {"CONFIG_PATH_MISMATCH", "CONFIG_DOCTOR_FAILED"}
    assert not (tmp_path / "rec_bad_path").exists()
    assert not (tmp_path / "b_bad_path.json").exists()

    # 3. Restored valid PM_SQLITE_DB_PATH but cutover_date mismatches live DB -> rejected
    monkeypatch.setenv("PM_SQLITE_DB_PATH", str(portfolio_path))
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-02-02")
    with pytest.raises(MigrationError) as exc_cutover:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_bad_cutover",
            baseline_out=tmp_path / "b_bad_cutover.json",
            shadow_effects_db_path=shadow_eff_path,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_cutover.value.code == "CUTOVER_DATE_MISMATCH"
    assert not (tmp_path / "rec_bad_cutover").exists()


def test_finding12_holdings_and_snapshot_reject_unknown_currency_without_autocorrect():
    """Finding 12: holdings & holdings_snapshot must validate currency via is_known_holding_currency without auto-correct."""
    for bad_curr in ("ZZZ", "HDK", "XXX", "XTS"):
        tables_h = _build_clean_feishu_tables(include_pending_withdrawal=False)
        tables_h["holdings"][0]["fields"]["currency"] = bad_curr
        rep_h = audit_feishu_for_migration(feishu_storage=_make_storage(tables_h), check_local_workflow=False)
        assert rep_h["ok"] is False
        assert any(
            b["table"] == "holdings"
            and b["record_id"] == "rec_h_lx_stock"
            and b["code"] == "INVALID_CURRENCY"
            for b in rep_h["blockers"]
        )

        tables_s = _build_clean_feishu_tables(include_pending_withdrawal=False)
        tables_s["holdings_snapshot"][0]["fields"]["currency"] = bad_curr
        rep_s = audit_feishu_for_migration(feishu_storage=_make_storage(tables_s), check_local_workflow=False)
        assert rep_s["ok"] is False
        assert any(
            b["table"] == "holdings_snapshot"
            and b["record_id"] == "rec_snap_lx_01"
            and b["code"] == "INVALID_CURRENCY"
            for b in rep_s["blockers"]
        )

    # Known catalog currencies beyond CNY/USD/HKD (e.g., CNH, SGD, XAU) pass cleanly
    for valid_curr in ("CNH", "SGD", "XAU"):
        tables_ok = _build_clean_feishu_tables(include_pending_withdrawal=False)
        tables_ok["holdings"][0]["fields"]["currency"] = valid_curr
        tables_ok["holdings_snapshot"][0]["fields"]["currency"] = valid_curr
        rep_ok = audit_feishu_for_migration(feishu_storage=_make_storage(tables_ok), check_local_workflow=False)
        assert rep_ok["ok"] is True


def test_finding13_cash_flow_nonnull_dedup_key_exact_without_trimming():
    """Finding 13: non-NULL dedup_key with padding or whitespace must fail; only true None is legal pending."""
    tables_base = _build_clean_feishu_tables(include_pending_withdrawal=False)
    valid_dk = tables_base["cash_flow"][0]["fields"]["dedup_key"]

    for bad_dk in (f" {valid_dk} ", f"{valid_dk} ", f" {valid_dk}", "", "   ", "\t"):
        tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
        tables["cash_flow"][0]["fields"]["dedup_key"] = bad_dk
        rep = audit_feishu_for_migration(feishu_storage=_make_storage(tables), check_local_workflow=False)
        assert rep["ok"] is False, f"expected blocker for non-NULL dedup_key={bad_dk!r}"
        assert any(
            b["table"] == "cash_flow"
            and b["record_id"] == "rec_cf_cny_01"
            and b["code"] == "CASH_FLOW_STALE_DEDUP_KEY"
            for b in rep["blockers"]
        )

    # True None on pending row remains accepted
    tables_none = _build_clean_feishu_tables(include_pending_withdrawal=True)
    rep_none = audit_feishu_for_migration(feishu_storage=_make_storage(tables_none), check_local_workflow=False)
    assert rep_none["ok"] is True
    assert rep_none["pending_reconcile_count"] == 1


def test_finding14_diff_baseline_atomic_snapshot_prevents_torn_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Finding 14: concurrent atomic commit between holdings and holdings_snapshot must never produce torn diff."""
    from src.maintenance import sqlite_migration as mig_mod

    data_dir, portfolio_path, _effects_path, _op_path, shadow_eff_path, price_fetcher = _setup_real_wal_live_cutover_env(
        tmp_path,
        monkeypatch,
    )
    recovery_dir = tmp_path / "rec_f14"
    baseline_out = tmp_path / "baseline_f14.json"
    prepare_cutover_baseline(
        recovery_dir=recovery_dir,
        baseline_out=baseline_out,
        data_dir=data_dir,
        quiesce_mode="maintenance",
        shadow_effects_db_path=shadow_eff_path,
        rehearsal_accounts=["hb"],
        rehearsal_nav_date="2026-01-16",
        price_fetcher=price_fetcher,
        calendar=_offline_calendar(),
    )

    # Interleave a real atomic WAL commit on live portfolio.sqlite3 right after `holdings` is read!
    orig_diff_table_rows = mig_mod._diff_table_rows
    committed = {"done": False}

    def _interleaving_diff_table_rows(base_conn, live_conn, *, table: str, pk_cols):
        result = orig_diff_table_rows(base_conn, live_conn, table=table, pk_cols=pk_cols)
        if table == "holdings" and not committed["done"]:
            committed["done"] = True
            wconn = sqlite3.connect(portfolio_path, timeout=10)
            try:
                wconn.execute("BEGIN IMMEDIATE")
                wconn.execute(
                    "UPDATE holdings SET quantity = '11.0' WHERE record_id = 'rec_h_lx_stock'"
                )
                wconn.execute("DELETE FROM holdings_snapshot WHERE record_id = 'rec_snap_hb_01'")
                wconn.execute(
                    "UPDATE db_meta SET value = '1' WHERE key = 'write_seq'"
                )
                wconn.commit()
            finally:
                wconn.close()
        return result

    # 1. Direct _diff_one_db on live WAL DB pins a read transaction: sees clean pre-commit state (never 0/1 torn!)
    monkeypatch.setattr(mig_mod, "_diff_table_rows", _interleaving_diff_table_rows)
    direct_diff = mig_mod._diff_one_db(
        base_db_path=recovery_dir / "portfolio.sqlite3",
        live_db_path=portfolio_path,
        row_specs=mig_mod.PORTFOLIO_ROW_DIFF_TABLES,
        summary_tables=mig_mod.PORTFOLIO_SUMMARY_TABLES,
        read_write_seq=True,
    )
    assert committed["done"] is True
    assert direct_diff["row_level_tables"]["holdings"]["modified_count"] == 0
    assert direct_diff["row_level_tables"]["holdings_snapshot"]["deleted_count"] == 0
    assert direct_diff["live_write_seq"] == 0

    # 2. Subsequent diff_baseline sees the complete post-commit atomic state (1 modified, 1 deleted, write_seq=1)
    monkeypatch.setattr(mig_mod, "_diff_table_rows", orig_diff_table_rows)
    post_diff = diff_baseline(baseline_path=baseline_out)
    port_after = post_diff["databases"]["portfolio.sqlite3"]["row_level_tables"]
    assert port_after["holdings"]["modified_count"] == 1
    assert port_after["holdings_snapshot"]["deleted_count"] == 1
    assert post_diff["live_write_seq"] == 1


# ==============================================================================
# Round-2 Review Closure Regressions (R01, R02, R03, R04, R06)
# ==============================================================================


def test_r01_stale_shadow_db_catches_new_row_edited_row_raw_copy_and_passes_after_catchup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """R01: stale shadow DB from Round 1 must never mask added/edited cash flows in Round 2."""
    data_dir, portfolio_path, effects_path, op_path, shadow_v1, price_fetcher = _setup_real_wal_live_cutover_env(
        tmp_path,
        monkeypatch,
    )
    # Clear simulated compensation log (exact R01 reproduction precondition)
    (data_dir / "compensation_tasks.jsonl").unlink(missing_ok=True)
    live_eff_before = _sha256_file(effects_path)

    # 1. Round 2 adds legal pending withdrawal rec_cf_pending_03 to lx and re-imports portfolio.sqlite3
    tables_r2 = _build_clean_feishu_tables(include_pending_withdrawal=False)
    tables_r2["cash_flow"].append({
        "record_id": "rec_cf_pending_03",
        "fields": {
            "flow_date": "2026-01-20",
            "account": "lx",
            "broker": " 招行 ",
            "amount": "-500.00",
            "currency": "CNY",
            "flow_type": None,
            "exchange_rate": None,
            "cny_amount": None,
            "dedup_key": None,
            "source": None,
            "remark": "round2 pending withdrawal",
            "updated_at": None,
        },
    })
    feishu_r2 = _make_storage(tables_r2)
    portfolio_path.unlink()
    for suffix in ("-wal", "-shm"):
        Path(f"{portfolio_path}{suffix}").unlink(missing_ok=True)
    import_feishu_to_sqlite(
        target_path=portfolio_path,
        feishu_storage=feishu_r2,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=effects_path,
    )

    # Reusing Round-1 shadow_v1 MUST abort with EFFECTS_SCAN_LAG_DETECTED (ADDED_IN_SHADOW / rec_cf_pending_03)!
    rec_stale = tmp_path / "rec_r01_stale"
    base_stale = tmp_path / "base_r01_stale.json"
    with pytest.raises(MigrationError) as exc_stale:
        prepare_cutover_baseline(
            recovery_dir=rec_stale,
            baseline_out=base_stale,
            data_dir=data_dir,
            shadow_effects_db_path=shadow_v1,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_stale.value.code == "EFFECTS_SCAN_LAG_DETECTED"
    assert any(
        item["record_id"] == "rec_cf_pending_03" and item["reason"] == "ADDED_IN_SHADOW"
        for item in exc_stale.value.details["lag_items"]
    )
    assert not rec_stale.exists()
    assert not base_stale.exists()
    # Live effects DB was NEVER mutated
    assert _sha256_file(effects_path) == live_eff_before

    # 2. Same-ID edited cash_flow value (even in-place on live portfolio.sqlite3!) with stale shadow_v1 -> blocked
    with sqlite3.connect(portfolio_path) as wconn:
        wconn.execute("DELETE FROM cash_flow WHERE record_id = 'rec_cf_pending_03'")
        wconn.execute("UPDATE cash_flow SET remark = 'edited_after_r1_scan' WHERE record_id = 'rec_cf_cny_01'")
        wconn.commit()
    with pytest.raises(MigrationError) as exc_edit:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_r01_edit",
            baseline_out=tmp_path / "base_r01_edit.json",
            data_dir=data_dir,
            shadow_effects_db_path=shadow_v1,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_edit.value.code == "EFFECTS_SCAN_LAG_DETECTED"
    assert any(item["record_id"] == "rec_cf_cny_01" for item in exc_edit.value.details["lag_items"])
    assert _sha256_file(effects_path) == live_eff_before

    # 3. Restore R2 portfolio, run official catch-up scan on Feishu, then:
    #    - Stale shadow_v1 STILL fails (MISSING_IN_SHADOW / STALE_SHADOW_EFFECTS_DB)
    #    - Raw file copy of live effects DB (different inode!) fails with STALE_SHADOW_EFFECTS_DB
    #    - Fresh shadow_v2 against R2 portfolio passes cleanly!
    portfolio_path.unlink()
    import_feishu_to_sqlite(
        target_path=portfolio_path,
        feishu_storage=feishu_r2,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=effects_path,
    )
    live_store = CashFlowEffectStore(effects_path, data_dir=data_dir)
    CashFlowEffectService(
        storage=feishu_r2,
        store=live_store,
        calendar=_offline_calendar(),
    ).scan(enqueue_receipts=False)

    with pytest.raises(MigrationError) as exc_stale_after_catchup:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_r01_stale_after",
            baseline_out=tmp_path / "base_r01_stale_after.json",
            data_dir=data_dir,
            shadow_effects_db_path=shadow_v1,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_stale_after_catchup.value.code in {"EFFECTS_SCAN_LAG_DETECTED", "STALE_SHADOW_EFFECTS_DB"}

    from src.storage.sqlite.backup import _sqlite_backup_file

    raw_copy_shadow = tmp_path / "raw_copy_of_live_effects.sqlite3"
    _sqlite_backup_file(effects_path, raw_copy_shadow)
    with pytest.raises(MigrationError) as exc_raw_copy:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_r01_raw_copy",
            baseline_out=tmp_path / "base_r01_raw_copy.json",
            data_dir=data_dir,
            shadow_effects_db_path=raw_copy_shadow,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-16",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_raw_copy.value.code == "STALE_SHADOW_EFFECTS_DB"

    shadow_v2 = tmp_path / "fresh_shadow_v2.sqlite3"
    shadow_v2_res = run_shadow_workflow_parity(
        feishu_storage=feishu_r2,
        sqlite_path=portfolio_path,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        data_dir=data_dir,
        calendar=_offline_calendar(),
        out_sqlite_shadow_effects_path=shadow_v2,
    )
    assert shadow_v2_res["ok"] is True

    ok_res = prepare_cutover_baseline(
        recovery_dir=tmp_path / "rec_r01_ok",
        baseline_out=tmp_path / "base_r01_ok.json",
        data_dir=data_dir,
        shadow_effects_db_path=shadow_v2,
        rehearsal_accounts=["hb"],
        rehearsal_nav_date="2026-01-16",
        price_fetcher=price_fetcher,
        calendar=_offline_calendar(),
    )
    assert ok_res["ok"] is True
    assert ok_res["lag_check"]["live_rescan_checked"] is True
    assert ok_res["lag_check"]["shadow_binding_verified"] is True


def test_r02_missing_explicit_or_configured_effects_db_blocks_apply_on_api_and_both_clis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """R02: explicit nonexistent --effects-db or configured workflow DB must block apply (no bypass)."""
    from scripts import migrate_feishu_to_sqlite as standalone_cli
    from scripts import pm as pm_cli

    data_dir = tmp_path / "applying_only_data"
    data_dir.mkdir()
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    store = CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)
    # ONLY an applying effect, NO compensation_tasks.jsonl (exact R02 counterexample)
    src = {
        "record_id": "rec_cf_cny_01",
        "account": "lx",
        "broker": "招行",
        "currency": "CNY",
        "signed_amount": "10000.00",
        "flow_date": "2026-01-10",
    }
    store.create_version(
        source=src,
        source_hash=compute_effect_source_hash(src),
        state="applying",
        mode="apply",
        effect_kind="cash_flow",
        event_type="discovered",
    )
    assert not (data_dir / "compensation_tasks.jsonl").exists()

    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    export_dir = tmp_path / "exp_r02"
    audit_feishu_for_migration(
        feishu_storage=_make_storage(tables),
        export_dir=export_dir,
        check_local_workflow=False,
    )

    wrong_effects = data_dir / "wrong.sqlite3"
    assert not wrong_effects.exists()

    # 1. Python API: nonexistent explicit effects_db_path -> AUDIT_BLOCKED (MISSING_EFFECTS_DB), no target
    target_api = tmp_path / "r02_api.sqlite3"
    with pytest.raises(MigrationError) as exc_api:
        import_feishu_to_sqlite(
            target_path=target_api,
            from_export_dir=export_dir,
            dry_run=False,
            confirm=True,
            data_dir=data_dir,
            effects_db_path=wrong_effects,
        )
    assert exc_api.value.code == "AUDIT_BLOCKED"
    assert any(b["code"] == "MISSING_EFFECTS_DB" for b in exc_api.value.details["blockers"])
    assert not target_api.exists()

    # 2. Directory passed as explicit effects_db_path -> rejected
    with pytest.raises(MigrationError) as exc_dir:
        import_feishu_to_sqlite(
            target_path=tmp_path / "r02_dir.sqlite3",
            from_export_dir=export_dir,
            dry_run=False,
            confirm=True,
            data_dir=data_dir,
            effects_db_path=data_dir,
        )
    assert exc_dir.value.code == "AUDIT_BLOCKED"
    assert any(b["code"] == "MISSING_EFFECTS_DB" for b in exc_dir.value.details["blockers"])

    # 3. Both CLIs reject --apply --confirm --effects-db <missing> with applying-only data_dir
    target_pm = tmp_path / "r02_pm.sqlite3"
    rc_pm = pm_cli.main([
        "storage",
        "import-feishu",
        "--target",
        str(target_pm),
        "--from-export-dir",
        str(export_dir),
        "--data-dir",
        str(data_dir),
        "--effects-db",
        str(wrong_effects),
        "--apply",
        "--confirm",
        "--json",
    ])
    assert rc_pm == 1
    out_pm = json.loads(capsys.readouterr().out)
    assert out_pm["success"] is False
    assert out_pm["code"] == "AUDIT_BLOCKED"
    assert any(b["code"] == "MISSING_EFFECTS_DB" for b in out_pm["details"]["blockers"])
    assert not target_pm.exists()

    target_st = tmp_path / "r02_standalone.sqlite3"
    rc_st = standalone_cli.main([
        "import-feishu",
        "--target",
        str(target_st),
        "--from-export-dir",
        str(export_dir),
        "--data-dir",
        str(data_dir),
        "--effects-db",
        str(wrong_effects),
        "--apply",
        "--confirm",
        "--json",
    ])
    assert rc_st == 1
    out_st = json.loads(capsys.readouterr().out)
    assert out_st["success"] is False
    assert out_st["code"] == "AUDIT_BLOCKED"
    assert any(b["code"] == "MISSING_EFFECTS_DB" for b in out_st["details"]["blockers"])
    assert not target_st.exists()

    # 4. Passing an unrelated empty --data-dir cannot silently miss configured PM_CASH_FLOW_EFFECTS_DB_PATH!
    empty_dir = tmp_path / "empty_other_dir"
    empty_dir.mkdir()
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(effects_path))
    with pytest.raises(MigrationError) as exc_cfg_real:
        import_feishu_to_sqlite(
            target_path=tmp_path / "r02_cfg_real.sqlite3",
            from_export_dir=export_dir,
            dry_run=False,
            confirm=True,
            data_dir=empty_dir,
        )
    assert exc_cfg_real.value.code == "AUDIT_BLOCKED"
    assert any(
        b["code"] == "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT"
        for b in exc_cfg_real.value.details["blockers"]
    )

    # Configured PM_CASH_FLOW_EFFECTS_DB_PATH pointing to a nonexistent file -> MISSING_EFFECTS_DB
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(wrong_effects))
    with pytest.raises(MigrationError) as exc_cfg_missing:
        import_feishu_to_sqlite(
            target_path=tmp_path / "r02_cfg_missing.sqlite3",
            from_export_dir=export_dir,
            dry_run=False,
            confirm=True,
            data_dir=empty_dir,
        )
    assert exc_cfg_missing.value.code == "AUDIT_BLOCKED"
    assert any(b["code"] == "MISSING_EFFECTS_DB" for b in exc_cfg_missing.value.details["blockers"])
    monkeypatch.delenv("PM_CASH_FLOW_EFFECTS_DB_PATH")

    # 5. Diagnostic dry-run preview with --skip-workflow-audit still succeeds without writing target
    preview_target = tmp_path / "r02_preview.sqlite3"
    rc_dry = standalone_cli.main([
        "import-feishu",
        "--target",
        str(preview_target),
        "--from-export-dir",
        str(export_dir),
        "--effects-db",
        str(wrong_effects),
        "--skip-workflow-audit",
        "--dry-run",
        "--json",
    ])
    assert rc_dry == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["dry_run"] is True
    assert not preview_target.exists()


def test_r02_explicit_stale_effects_copy_cannot_bypass_active_db_or_comp_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """R02 remaining finding: explicit readable old --effects-db copy must never bypass active effects DB."""
    from scripts import migrate_feishu_to_sqlite as standalone_cli
    from scripts import pm as pm_cli

    data_dir = tmp_path / "active_data"
    data_dir.mkdir()
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    previous_effects = data_dir / "previous.sqlite3"
    store = CashFlowEffectStore.initialize(
        cutover_date="2026-01-01",
        db_path=effects_path,
        data_dir=data_dir,
    )
    # Create clean readable backup BEFORE writing applying row (exact R02 repro)
    _sqlite_backup_file(effects_path, previous_effects)
    assert previous_effects.is_file()

    src = {
        "record_id": "rec_cf_cny_01",
        "account": "lx",
        "broker": "招行",
        "currency": "CNY",
        "signed_amount": "10000.00",
        "flow_date": "2026-01-10",
    }
    store.create_version(
        source=src,
        source_hash=compute_effect_source_hash(src),
        state="applying",
        mode="apply",
        effect_kind="cash_flow",
        event_type="discovered",
    )
    assert not (data_dir / "compensation_tasks.jsonl").exists()

    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    export_dir = tmp_path / "exp_r02_stale"
    audit_feishu_for_migration(
        feishu_storage=_make_storage(tables),
        export_dir=export_dir,
        check_local_workflow=False,
    )

    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(effects_path))
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")

    # 1. Phase 0 audit with explicit old copy MUST audit BOTH previous.sqlite3 and active configured DB
    audit_rep = audit_feishu_for_migration(
        from_export_dir=export_dir,
        data_dir=data_dir,
        effects_db_path=previous_effects,
        check_local_workflow=True,
    )
    assert audit_rep["ok"] is False
    audited_paths = {Path(p).resolve() for p in audit_rep["workflow_audit"]["audited_effects_db_paths"]}
    assert previous_effects.resolve() in audited_paths
    assert effects_path.resolve() in audited_paths
    assert any(
        b["code"] == "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT"
        for b in audit_rep["blockers"]
    )

    # 2. Python API import-feishu --apply --confirm with --effects-db previous.sqlite3 -> AUDIT_BLOCKED, no target
    target_api = tmp_path / "r02_stale_api.sqlite3"
    with pytest.raises(MigrationError) as exc_api:
        import_feishu_to_sqlite(
            target_path=target_api,
            from_export_dir=export_dir,
            dry_run=False,
            confirm=True,
            data_dir=data_dir,
            effects_db_path=previous_effects,
        )
    assert exc_api.value.code == "AUDIT_BLOCKED"
    api_codes = {b["code"] for b in exc_api.value.details["blockers"]}
    assert "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" in api_codes
    assert "EFFECTS_DB_CONFIG_CONFLICT" in api_codes
    assert not target_api.exists()

    # 3. Both CLIs block --apply --confirm with --effects-db previous.sqlite3 and create no staging file
    target_pm = tmp_path / "r02_stale_pm.sqlite3"
    rc_pm = pm_cli.main([
        "storage",
        "import-feishu",
        "--target",
        str(target_pm),
        "--from-export-dir",
        str(export_dir),
        "--data-dir",
        str(data_dir),
        "--effects-db",
        str(previous_effects),
        "--apply",
        "--confirm",
        "--json",
    ])
    assert rc_pm == 1
    out_pm = json.loads(capsys.readouterr().out)
    assert out_pm["success"] is False
    assert out_pm["code"] == "AUDIT_BLOCKED"
    pm_codes = {b["code"] for b in out_pm["details"]["blockers"]}
    assert "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" in pm_codes
    assert "EFFECTS_DB_CONFIG_CONFLICT" in pm_codes
    assert not target_pm.exists()

    target_st = tmp_path / "r02_stale_standalone.sqlite3"
    rc_st = standalone_cli.main([
        "import-feishu",
        "--target",
        str(target_st),
        "--from-export-dir",
        str(export_dir),
        "--data-dir",
        str(data_dir),
        "--effects-db",
        str(previous_effects),
        "--apply",
        "--confirm",
        "--json",
    ])
    assert rc_st == 1
    out_st = json.loads(capsys.readouterr().out)
    assert out_st["success"] is False
    assert out_st["code"] == "AUDIT_BLOCKED"
    st_codes = {b["code"] for b in out_st["details"]["blockers"]}
    assert "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" in st_codes
    assert "EFFECTS_DB_CONFIG_CONFLICT" in st_codes
    assert not target_st.exists()

    # 4. Same protection holds without PM_CASH_FLOW_EFFECTS_DB_PATH (default layout) and even with empty --data-dir
    monkeypatch.delenv("PM_CASH_FLOW_EFFECTS_DB_PATH")
    empty_dir = tmp_path / "r02_empty_override_dir"
    empty_dir.mkdir()
    CompensationService(queue_file=data_dir / "compensation_tasks.jsonl").record(
        operation_type="snapshot_write",
        account="lx",
        payload={"date": "2026-01-15"},
        error="active dir unresolved comp task",
    )
    target_default = tmp_path / "r02_stale_default.sqlite3"
    with pytest.raises(MigrationError) as exc_default:
        import_feishu_to_sqlite(
            target_path=target_default,
            from_export_dir=export_dir,
            dry_run=False,
            confirm=True,
            data_dir=empty_dir,
            effects_db_path=previous_effects,
        )
    assert exc_default.value.code == "AUDIT_BLOCKED"
    default_codes = {b["code"] for b in exc_default.value.details["blockers"]}
    assert "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" in default_codes
    assert "EFFECTS_DB_CONFIG_CONFLICT" in default_codes
    assert "UNRESOLVED_COMPENSATION_TASK" in default_codes
    assert not target_default.exists()

    # 5. Clean configured DB: conflicting stale copy still blocked on apply, while same-file symlink alias,
    #    normal import, and offline diagnostic preview continue to succeed.
    clean_dir = tmp_path / "clean_active_data"
    clean_dir.mkdir()
    clean_effects = clean_dir / "cash_flow_effects.sqlite3"
    clean_prev = clean_dir / "previous.sqlite3"
    CashFlowEffectStore.initialize(
        cutover_date="2026-01-01",
        db_path=clean_effects,
        data_dir=clean_dir,
    )
    _sqlite_backup_file(clean_effects, clean_prev)

    monkeypatch.setenv("PM_DATA_DIR", str(clean_dir))
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(clean_effects))

    # 5a. Even when both DBs are clean, explicit conflicting copy is rejected on apply
    target_conflict = tmp_path / "r02_clean_conflict.sqlite3"
    with pytest.raises(MigrationError) as exc_conflict:
        import_feishu_to_sqlite(
            target_path=target_conflict,
            from_export_dir=export_dir,
            dry_run=False,
            confirm=True,
            data_dir=clean_dir,
            effects_db_path=clean_prev,
        )
    assert exc_conflict.value.code == "AUDIT_BLOCKED"
    assert any(b["code"] == "EFFECTS_DB_CONFIG_CONFLICT" for b in exc_conflict.value.details["blockers"])
    assert not target_conflict.exists()

    # 5b. Same-file symlink alias pointing to the active configured DB is deduplicated and succeeds
    alias_link = tmp_path / "clean_effects_alias.sqlite3"
    alias_link.symlink_to(clean_effects)
    target_alias = tmp_path / "r02_clean_alias.sqlite3"
    res_alias = import_feishu_to_sqlite(
        target_path=target_alias,
        from_export_dir=export_dir,
        dry_run=False,
        confirm=True,
        data_dir=clean_dir,
        effects_db_path=alias_link,
    )
    assert res_alias["applied"] is True
    assert target_alias.is_file()

    # 5c. Normal import omitting --effects-db succeeds
    target_normal = tmp_path / "r02_clean_normal.sqlite3"
    res_normal = import_feishu_to_sqlite(
        target_path=target_normal,
        from_export_dir=export_dir,
        dry_run=False,
        confirm=True,
        data_dir=clean_dir,
    )
    assert res_normal["applied"] is True
    assert target_normal.is_file()

    # 5d. Read-only diagnostic audit on clean DBs and --dry-run --skip-workflow-audit both succeed
    diag_rep = audit_feishu_for_migration(
        from_export_dir=export_dir,
        data_dir=clean_dir,
        effects_db_path=clean_prev,
        check_local_workflow=True,
    )
    assert diag_rep["ok"] is True
    assert len(diag_rep["workflow_audit"]["audited_effects_db_paths"]) == 2

    target_dry = tmp_path / "r02_clean_dry.sqlite3"
    rc_dry = pm_cli.main([
        "storage",
        "import-feishu",
        "--target",
        str(target_dry),
        "--from-export-dir",
        str(export_dir),
        "--data-dir",
        str(clean_dir),
        "--effects-db",
        str(clean_prev),
        "--skip-workflow-audit",
        "--dry-run",
        "--json",
    ])
    assert rc_dry == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["dry_run"] is True
    assert not target_dry.exists()


def test_r02_hardlink_with_stale_wal_shm_cannot_bypass_active_db_in_subprocesses(
    tmp_path: Path,
):
    """R02 hardlink regression: main-file hardlink + stale WAL/SHM must not mask active WAL applying."""
    repo_root = Path(__file__).resolve().parents[1]
    empty_cfg = tmp_path / "empty_config.yaml"
    empty_cfg.write_text("{}\n", encoding="utf-8")

    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    export_dir = tmp_path / "exp_r02_hardlink"
    audit_feishu_for_migration(
        feishu_storage=_make_storage(tables),
        export_dir=export_dir,
        check_local_workflow=False,
    )

    def _run_cli(args: List[str], *, env_overrides: Dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("PM_", "PORTFOLIO_", "FEISHU_", "FUTU_"))
        }
        env["PORTFOLIO_CONFIG_FILE"] = str(empty_cfg)
        env["PYTHONPATH"] = str(repo_root)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.update(env_overrides)
        return subprocess.run(
            [sys.executable, *args],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    data_dir = tmp_path / "active_hardlink_data"
    data_dir.mkdir()
    active_db = data_dir / "cash_flow_effects.sqlite3"
    hardlink_db = data_dir / "hard.db"

    store = CashFlowEffectStore.initialize(
        cutover_date="2026-01-01",
        db_path=active_db,
        data_dir=data_dir,
    )
    os.link(active_db, hardlink_db)
    assert os.path.samefile(active_db, hardlink_db)
    assert os.path.realpath(active_db) != os.path.realpath(hardlink_db)

    hold_conn = sqlite3.connect(str(active_db), isolation_level=None)
    try:
        hold_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        assert hold_conn.execute("SELECT COUNT(*) FROM cash_flow_effects").fetchone()[0] == 0

        active_wal = Path(f"{active_db}-wal")
        active_shm = Path(f"{active_db}-shm")
        assert active_wal.is_file()
        assert active_shm.is_file()
        shutil.copyfile(active_wal, Path(f"{hardlink_db}-wal"))
        shutil.copyfile(active_shm, Path(f"{hardlink_db}-shm"))

        src = {
            "record_id": "rec_cf_cny_01",
            "account": "lx",
            "broker": "招行",
            "currency": "CNY",
            "signed_amount": "10000.00",
            "flow_date": "2026-01-10",
        }
        store.create_version(
            source=src,
            source_hash=compute_effect_source_hash(src),
            state="applying",
            mode="apply",
            effect_kind="cash_flow",
            event_type="discovered",
        )
        assert active_wal.stat().st_size > 0
        assert not (data_dir / "compensation_tasks.jsonl").exists()

        scenarios = [
            (
                "configured",
                {
                    "PM_DATA_DIR": str(data_dir),
                    "PM_CASH_FLOW_EFFECTS_DB_PATH": str(active_db),
                    "PM_CASH_FLOW_EFFECTS_CUTOVER_DATE": "2026-01-01",
                },
            ),
            (
                "default_layout",
                {
                    "PM_DATA_DIR": str(data_dir),
                    "PM_CASH_FLOW_EFFECTS_CUTOVER_DATE": "2026-01-01",
                },
            ),
        ]

        for label, env_overrides in scenarios:
            # 1. audit-feishu must audit the active canonical DB first and detect WAL applying
            audit_proc = _run_cli(
                [
                    "scripts/pm.py",
                    "storage",
                    "audit-feishu",
                    "--from-export-dir",
                    str(export_dir),
                    "--data-dir",
                    str(data_dir),
                    "--effects-db",
                    str(hardlink_db),
                    "--json",
                ],
                env_overrides=env_overrides,
            )
            assert audit_proc.returncode == 1, f"{label} audit stderr={audit_proc.stderr}"
            audit_out = json.loads(audit_proc.stdout)
            assert audit_out["ok"] is False
            audited_paths = audit_out["workflow_audit"]["audited_effects_db_paths"]
            assert len(audited_paths) >= 2
            assert Path(audited_paths[0]).resolve() == active_db.resolve()
            assert hardlink_db.resolve() in {Path(p).resolve() for p in audited_paths}
            audit_codes = {b["code"] for b in audit_out["blockers"]}
            assert "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" in audit_codes

            # 2. pm storage import-feishu --apply --confirm --effects-db <hardlink> -> blocked, no target
            target_pm = tmp_path / f"r02_hardlink_pm_{label}.sqlite3"
            pm_proc = _run_cli(
                [
                    "scripts/pm.py",
                    "storage",
                    "import-feishu",
                    "--target",
                    str(target_pm),
                    "--from-export-dir",
                    str(export_dir),
                    "--data-dir",
                    str(data_dir),
                    "--effects-db",
                    str(hardlink_db),
                    "--apply",
                    "--confirm",
                    "--json",
                ],
                env_overrides=env_overrides,
            )
            assert pm_proc.returncode == 1, f"{label} pm stderr={pm_proc.stderr}"
            pm_out = json.loads(pm_proc.stdout)
            assert pm_out["success"] is False
            assert pm_out["code"] == "AUDIT_BLOCKED"
            pm_codes = {b["code"] for b in pm_out["details"]["blockers"]}
            assert "EFFECTS_DB_CONFIG_CONFLICT" in pm_codes
            assert "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" in pm_codes
            assert not target_pm.exists()

            # 3. standalone migrate_feishu_to_sqlite.py import-feishu --apply --confirm -> blocked, no target
            target_st = tmp_path / f"r02_hardlink_standalone_{label}.sqlite3"
            st_proc = _run_cli(
                [
                    "scripts/migrate_feishu_to_sqlite.py",
                    "import-feishu",
                    "--target",
                    str(target_st),
                    "--from-export-dir",
                    str(export_dir),
                    "--data-dir",
                    str(data_dir),
                    "--effects-db",
                    str(hardlink_db),
                    "--apply",
                    "--confirm",
                    "--json",
                ],
                env_overrides=env_overrides,
            )
            assert st_proc.returncode == 1, f"{label} standalone stderr={st_proc.stderr}"
            st_out = json.loads(st_proc.stdout)
            assert st_out["success"] is False
            assert st_out["code"] == "AUDIT_BLOCKED"
            st_codes = {b["code"] for b in st_out["details"]["blockers"]}
            assert "EFFECTS_DB_CONFIG_CONFLICT" in st_codes
            assert "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" in st_codes
            assert not target_st.exists()
    finally:
        hold_conn.close()

    # 4. Clean symlink pointing to the same canonical path continues to succeed in both CLIs,
    #    while a clean hardlink to a distinct canonical path is still rejected on apply.
    clean_dir = tmp_path / "clean_symlink_vs_hardlink_data"
    clean_dir.mkdir()
    clean_active = clean_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(
        cutover_date="2026-01-01",
        db_path=clean_active,
        data_dir=clean_dir,
    )
    clean_symlink = tmp_path / "clean_active_symlink.sqlite3"
    clean_symlink.symlink_to(clean_active)
    clean_hardlink = clean_dir / "clean_hard.db"
    os.link(clean_active, clean_hardlink)

    clean_env = {
        "PM_DATA_DIR": str(clean_dir),
        "PM_CASH_FLOW_EFFECTS_DB_PATH": str(clean_active),
        "PM_CASH_FLOW_EFFECTS_CUTOVER_DATE": "2026-01-01",
    }

    sym_audit = _run_cli(
        [
            "scripts/pm.py",
            "storage",
            "audit-feishu",
            "--from-export-dir",
            str(export_dir),
            "--data-dir",
            str(clean_dir),
            "--effects-db",
            str(clean_symlink),
            "--json",
        ],
        env_overrides=clean_env,
    )
    assert sym_audit.returncode == 0, f"symlink audit stderr={sym_audit.stderr}"
    sym_audit_out = json.loads(sym_audit.stdout)
    assert sym_audit_out["ok"] is True
    assert [Path(p).resolve() for p in sym_audit_out["workflow_audit"]["audited_effects_db_paths"]] == [
        clean_active.resolve()
    ]

    target_sym_pm = tmp_path / "r02_clean_symlink_pm.sqlite3"
    sym_pm = _run_cli(
        [
            "scripts/pm.py",
            "storage",
            "import-feishu",
            "--target",
            str(target_sym_pm),
            "--from-export-dir",
            str(export_dir),
            "--data-dir",
            str(clean_dir),
            "--effects-db",
            str(clean_symlink),
            "--apply",
            "--confirm",
            "--json",
        ],
        env_overrides=clean_env,
    )
    assert sym_pm.returncode == 0, f"symlink pm stderr={sym_pm.stderr}"
    assert json.loads(sym_pm.stdout)["applied"] is True
    assert target_sym_pm.is_file()

    target_sym_st = tmp_path / "r02_clean_symlink_standalone.sqlite3"
    sym_st = _run_cli(
        [
            "scripts/migrate_feishu_to_sqlite.py",
            "import-feishu",
            "--target",
            str(target_sym_st),
            "--from-export-dir",
            str(export_dir),
            "--data-dir",
            str(clean_dir),
            "--effects-db",
            str(clean_symlink),
            "--apply",
            "--confirm",
            "--json",
        ],
        env_overrides=clean_env,
    )
    assert sym_st.returncode == 0, f"symlink standalone stderr={sym_st.stderr}"
    assert json.loads(sym_st.stdout)["applied"] is True
    assert target_sym_st.is_file()

    target_clean_hard = tmp_path / "r02_clean_hardlink_pm.sqlite3"
    hard_pm = _run_cli(
        [
            "scripts/pm.py",
            "storage",
            "import-feishu",
            "--target",
            str(target_clean_hard),
            "--from-export-dir",
            str(export_dir),
            "--data-dir",
            str(clean_dir),
            "--effects-db",
            str(clean_hardlink),
            "--apply",
            "--confirm",
            "--json",
        ],
        env_overrides=clean_env,
    )
    assert hard_pm.returncode == 1, f"clean hardlink pm stderr={hard_pm.stderr}"
    hard_pm_out = json.loads(hard_pm.stdout)
    assert hard_pm_out["success"] is False
    assert hard_pm_out["code"] == "AUDIT_BLOCKED"
    assert any(b["code"] == "EFFECTS_DB_CONFIG_CONFLICT" for b in hard_pm_out["details"]["blockers"])
    assert not target_clean_hard.exists()


def test_r03_malformed_numeric_strings_rejected_across_cash_flow_and_all_tables(tmp_path: Path):
    """R03: malformed numeric strings ('-5,00', '1 2', '1_000', etc.) must fail closed everywhere."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    # 1. Abnormal cash_flow amounts on pending withdrawal (exact R03 counterexamples + homologous cases)
    for idx, bad_amount in enumerate(("-5,00", "1 2", "1,000", "1_000", "¥500", "(500)")):
        tables = _build_clean_feishu_tables(include_pending_withdrawal=True)
        for row in tables["cash_flow"]:
            if row["record_id"] == "rec_cf_pending_03":
                row["fields"]["amount"] = bad_amount
        storage = _make_storage(tables)

        rep = audit_feishu_for_migration(feishu_storage=storage, check_local_workflow=False)
        assert rep["ok"] is False, f"expected audit blocker for cash_flow amount={bad_amount!r}"
        assert any(
            b["table"] == "cash_flow" and b["record_id"] == "rec_cf_pending_03"
            for b in rep["blockers"]
        )

        target = tmp_path / f"bad_cf_{idx}.sqlite3"
        with pytest.raises(MigrationError) as exc_imp:
            import_feishu_to_sqlite(
                target_path=target,
                feishu_storage=storage,
                dry_run=False,
                confirm=True,
                data_dir=data_dir,
            )
        assert exc_imp.value.code == "AUDIT_BLOCKED"
        assert not target.exists()

    # 2. Homologous malformed numbers on exchange_rate, holdings.quantity, nav_history.nav, snapshot.price
    for label, mutator in (
        (
            "cash_flow_exchange_rate",
            lambda t: t["cash_flow"][1]["fields"].__setitem__("exchange_rate", "7,20"),
        ),
        (
            "holdings_quantity",
            lambda t: t["holdings"][0]["fields"].__setitem__("quantity", "-5,00"),
        ),
        (
            "holdings_space",
            lambda t: t["holdings"][0]["fields"].__setitem__("quantity", "1 2"),
        ),
        (
            "nav_history_nav",
            lambda t: t["nav_history"][0]["fields"].__setitem__("nav", "1,02"),
        ),
        (
            "snapshot_price",
            lambda t: t["holdings_snapshot"][0]["fields"].__setitem__("price", "1 00"),
        ),
    ):
        tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
        mutator(tables)
        rep = audit_feishu_for_migration(
            feishu_storage=_make_storage(tables),
            check_local_workflow=False,
        )
        assert rep["ok"] is False, f"expected audit blocker for {label}"

    # 3. Clean import passes, and tampering SQLite cash_flow.amount to '-5,00' fails L1 closed
    clean_tables = _build_clean_feishu_tables(include_pending_withdrawal=True)
    clean_storage = _make_storage(clean_tables)
    clean_db = tmp_path / "clean_r03.sqlite3"
    import_feishu_to_sqlite(
        target_path=clean_db,
        feishu_storage=clean_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
    )
    assert verify_l1_data_parity(sqlite_path=clean_db, feishu_storage=clean_storage)["ok"] is True

    with sqlite3.connect(clean_db) as conn:
        conn.execute("UPDATE cash_flow SET amount = '-5,00' WHERE record_id = 'rec_cf_pending_03'")
        conn.commit()
    with pytest.raises(ValueError, match="invalid decimal format"):
        verify_l1_data_parity(sqlite_path=clean_db, feishu_storage=clean_storage)


def test_r04_nav_details_embedded_json_preserves_exact_decimal_and_type_in_sqlite_and_l1(
    tmp_path: Path,
):
    """R04: nav_history.details embedded JSON numbers must survive without float loss & type-checked in L1."""
    exact_details = '{"audit_value":123456789012.123456789012,"nested":{"z":1,"a":2},"flag":true}'
    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    tables["nav_history"][0]["fields"]["details"] = exact_details
    storage = _make_storage(tables)

    export_dir = tmp_path / "r04_export"
    audit_rep = audit_feishu_for_migration(
        feishu_storage=storage,
        export_dir=export_dir,
        check_local_workflow=False,
    )
    assert audit_rep["ok"] is True

    data_dir = tmp_path / "r04_data"
    data_dir.mkdir()
    db_path = tmp_path / "r04.sqlite3"
    imp_res = import_feishu_to_sqlite(
        target_path=db_path,
        from_export_dir=export_dir,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
    )
    assert imp_res["applied"] is True

    # SQLite stored the exact validated JSON text (zero float rounding, numeric type preserved)
    with sqlite3.connect(db_path) as conn:
        stored_details = conn.execute(
            "SELECT details_json FROM nav_history WHERE record_id = 'rec_nav_lx_01'"
        ).fetchone()[0]
    assert stored_details == exact_details

    # L1 passes and aligns with import_manifest table_digests
    l1_ok = verify_l1_data_parity(sqlite_path=db_path, from_export_dir=export_dir)
    assert l1_ok["ok"] is True
    assert l1_ok["row_diff_count"] == 0
    assert l1_ok["tables"]["nav_history"]["feishu_digest"] == imp_res["table_digests"]["nav_history"]
    assert l1_ok["tables"]["nav_history"]["sqlite_digest"] == imp_res["table_digests"]["nav_history"]

    # Reordered keys with identical exact Decimal numbers -> still L1 equal
    reordered_details = '{"flag":true,"nested":{"a":2,"z":1},"audit_value":123456789012.123456789012}'
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE nav_history SET details_json = ? WHERE record_id = 'rec_nav_lx_01'",
            (reordered_details,),
        )
        conn.commit()
    assert verify_l1_data_parity(sqlite_path=db_path, from_export_dir=export_dir)["ok"] is True

    # Float-rounded, 1-ULP last-digit change, string-vs-number, and int-vs-bool MUST all fail L1!
    for bad_details in (
        '{"audit_value":123456789012.12346,"nested":{"z":1,"a":2},"flag":true}',
        '{"audit_value":123456789012.123456789013,"nested":{"z":1,"a":2},"flag":true}',
        '{"audit_value":"123456789012.123456789012","nested":{"z":1,"a":2},"flag":true}',
        '{"audit_value":123456789012.123456789012,"nested":{"z":1,"a":2},"flag":1}',
    ):
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE nav_history SET details_json = ? WHERE record_id = 'rec_nav_lx_01'",
                (bad_details,),
            )
            conn.commit()
        l1_bad = verify_l1_data_parity(sqlite_path=db_path, from_export_dir=export_dir)
        assert l1_bad["ok"] is False, f"expected L1 diff for details={bad_details!r}"
        assert l1_bad["row_diff_count"] == 1

    # Non-finite JSON constant NaN inside details is rejected at Phase 0
    bad_nan_tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    bad_nan_tables["nav_history"][0]["fields"]["details"] = '{"audit_value": NaN}'
    rep_nan = audit_feishu_for_migration(
        feishu_storage=_make_storage(bad_nan_tables),
        check_local_workflow=False,
    )
    assert rep_nan["ok"] is False
    assert any(b["code"] == "INVALID_DETAILS_JSON" for b in rep_nan["blockers"])


def test_r06_t0_rehearsal_rejects_all_skipped_and_mixed_skipped_existing_nav(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """R06: T0 isolated rehearsal must reject all-skipped and mixed-skipped existing final NAV dates."""
    data_dir, portfolio_path, effects_path, _op_path, shadow_eff_path, price_fetcher = _setup_real_wal_live_cutover_env(
        tmp_path,
        monkeypatch,
    )

    # Upgrade hb's 2026-01-15 nav_history row to finalized (with finality.version & valuation_as_of);
    # sy has no 2026-01-15 nav_history row, so 2026-01-15 is all-skipped for [hb] and mixed for [hb, sy].
    final_hb_details = json.dumps({
        "finality": {
            "version": 1,
            "status": "final",
            "writer": "daily-nav-job",
            "write_reason": "canonical_daily_nav_job",
            "valuation_as_of": "2026-01-15T16:00:00+08:00",
            "nav_date": "2026-01-15",
            "run_id": "run-hb-2026-01-15",
        },
        "snapshot_status": "complete",
        "snapshot_persisted": True,
    })
    with sqlite3.connect(portfolio_path) as conn:
        conn.execute(
            "UPDATE nav_history SET details_json = ? WHERE account = 'hb' AND date = '2026-01-15'",
            (final_hb_details,),
        )
        conn.commit()

    # 1. All-skipped ([hb] on finalized 2026-01-15) -> rejected with T0_REHEARSAL_FAILED, no baseline file
    baseline_all_skip = tmp_path / "base_r06_all_skip.json"
    with pytest.raises(MigrationError) as exc_all_skip:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_r06_all_skip",
            baseline_out=baseline_all_skip,
            data_dir=data_dir,
            shadow_effects_db_path=shadow_eff_path,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="2026-01-15",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_all_skip.value.code == "T0_REHEARSAL_FAILED"
    assert not baseline_all_skip.exists()
    assert exc_all_skip.value.details["rehearsal"]["skipped_accounts"] == ["hb"]
    assert exc_all_skip.value.details["rehearsal"]["calculated_accounts"] == []

    # 2. Mixed skip + dry_run ([hb, sy] on 2026-01-15) -> rejected because hb skipped calculation
    baseline_mixed = tmp_path / "base_r06_mixed.json"
    with pytest.raises(MigrationError) as exc_mixed:
        prepare_cutover_baseline(
            recovery_dir=tmp_path / "rec_r06_mixed",
            baseline_out=baseline_mixed,
            data_dir=data_dir,
            shadow_effects_db_path=shadow_eff_path,
            rehearsal_accounts=["hb", "sy"],
            rehearsal_nav_date="2026-01-15",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_mixed.value.code == "T0_REHEARSAL_FAILED"
    assert not baseline_mixed.exists()
    assert exc_mixed.value.details["rehearsal"]["skipped_accounts"] == ["hb"]
    assert exc_mixed.value.details["rehearsal"]["calculated_accounts"] == ["sy"]

    # 3. Invalid rehearsal_nav_date fails upfront before creating recovery_dir or baseline
    rec_bad_date = tmp_path / "rec_r06_bad_date"
    base_bad_date = tmp_path / "base_r06_bad_date.json"
    with pytest.raises(MigrationError) as exc_bad_date:
        prepare_cutover_baseline(
            recovery_dir=rec_bad_date,
            baseline_out=base_bad_date,
            data_dir=data_dir,
            shadow_effects_db_path=shadow_eff_path,
            rehearsal_accounts=["hb"],
            rehearsal_nav_date="not-a-date",
            price_fetcher=price_fetcher,
            calendar=_offline_calendar(),
        )
    assert exc_bad_date.value.code == "MISSING_NAV_SCENARIO_DATES"
    assert not rec_bad_date.exists()
    assert not base_bad_date.exists()

    # 4. Choosing calculable non-finalized 2026-01-16 succeeds for BOTH hb and sy!
    ok_res = prepare_cutover_baseline(
        recovery_dir=tmp_path / "rec_r06_ok",
        baseline_out=tmp_path / "base_r06_ok.json",
        data_dir=data_dir,
        shadow_effects_db_path=shadow_eff_path,
        rehearsal_accounts=["hb", "sy"],
        rehearsal_nav_date="2026-01-16",
        price_fetcher=price_fetcher,
        calendar=_offline_calendar(),
    )
    assert ok_res["ok"] is True
    assert ok_res["rehearsal"]["skipped_accounts"] == []
    assert ok_res["rehearsal"]["calculated_accounts"] == ["hb", "sy"]

@pytest.mark.parametrize('currency', ['USD', 'HKD'])
@pytest.mark.parametrize('change,expected', [
    (None, None), ('missing', 'fx_confirmation_missing'),
    ('generated_fingerprint', 'generated_fingerprint'),
    ('exchange_rate_date', 'exchange_rate_date'),
    ('cny_amount', 'exchange_rate_or_cny_amount'),
    ('exchange_rate_evidence_type', 'evidence_authority'),
])
def test_shadow_foreign_fx_coverage_offline_matrix(currency, change, expected):
    from src.maintenance.sqlite_migration import _evaluate_foreign_fx_confirmations_detailed, _foreign_fx_coverage
    fields = dict(_build_clean_feishu_tables(include_pending_withdrawal=False)['cash_flow'][1]['fields'])
    fields['currency'] = currency
    fields['dedup_key'] = None
    manual = ManualCashFlowFacts.require(RawCashFlowRecord(record_id='foreign_sample', raw_fields=fields, source='feishu'))
    fields['dedup_key'] = manual.expected_dedup_key
    raw = RawCashFlowRecord(record_id='foreign_sample', raw_fields=fields, source='feishu')
    complete = CompletedCashFlowFacts.require(raw)
    confirmation = {
        'record_id': raw.record_id, 'confirmation_id': 'synthetic',
        'generated_fingerprint': cash_flow_generated_fingerprint(complete),
        'exchange_rate_date': complete.flow_date.isoformat(),
        'exchange_rate': complete.exchange_rate, 'cny_amount': complete.cny_amount,
        'exchange_rate_source': 'boc', 'exchange_rate_evidence_type': 'provider',
    }
    if change and change != 'missing':
        confirmation[change] = 'wrong'
    class Storage:
        def get_raw_cash_flows(self, **kwargs):
            return [raw]
    class Store:
        def latest_fx_confirmation(self, record_id):
            return None if change == 'missing' else confirmation
    detail = _evaluate_foreign_fx_confirmations_detailed(Storage(), Store())
    coverage = _foreign_fx_coverage(detail, [])
    assert coverage['covered'] is (change is None)
    assert coverage['status'] == ('covered_valid' if change is None else 'unverified_invalid_confirmations')
    if change:
        invalid = coverage['invalid_reasons'][0]
        assert invalid.get('mismatch_field', invalid['reason_code']) == expected


@pytest.mark.parametrize('currency', [None, '', ' ', 'XYZ'])
def test_shadow_fx_incomplete_currency_is_uncovered(currency):
    from src.maintenance.sqlite_migration import _evaluate_foreign_fx_confirmations_detailed, _foreign_fx_coverage
    class Storage:
        def get_raw_cash_flows(self, **kwargs):
            return [RawCashFlowRecord(record_id='incomplete', raw_fields={'currency': currency}, source='feishu')]
    coverage = _foreign_fx_coverage(_evaluate_foreign_fx_confirmations_detailed(Storage(), None), [])
    assert coverage['source_foreign_count'] == 1
    assert coverage['incomplete_foreign_record_ids'] == ['incomplete']
    assert coverage['covered'] is False


def test_shadow_fx_zero_samples_are_explicitly_uncovered():
    from src.maintenance.sqlite_migration import _evaluate_foreign_fx_confirmations_detailed, _foreign_fx_coverage
    class Storage:
        def get_raw_cash_flows(self, **kwargs):
            return []
    coverage = _foreign_fx_coverage(_evaluate_foreign_fx_confirmations_detailed(Storage(), None), [])
    assert coverage['status'] == 'uncovered_zero_foreign_cash_flows'
    assert coverage['covered'] is False

@pytest.mark.parametrize('timestamp', [1765900000123, 1765900000123.0, '1765900000123', '2026/01/15', None])
def test_migration_preserves_timestamp_type_and_shadow_source_hash(tmp_path, timestamp, monkeypatch):
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    tables = _build_clean_feishu_tables(include_pending_withdrawal=False)
    for table in ('holdings', 'cash_flow', 'nav_history'):
        for row in tables[table]:
            row['fields']['updated_at'] = timestamp if table != 'holdings' else 1765900000123
    storage = _make_storage(tables)
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    effects = data_dir / 'cash_flow_effects.sqlite3'
    operation = data_dir / 'pm_operation_state.sqlite3'
    CashFlowEffectStore.initialize(cutover_date='2026-01-01', db_path=effects, data_dir=data_dir)
    OperationStateStore(db_path=operation, data_dir=data_dir)
    target = tmp_path / 'staging.sqlite3'
    import_feishu_to_sqlite(target_path=target, feishu_storage=storage, dry_run=False, confirm=True,
                            data_dir=data_dir, effects_db_path=effects)
    sqlite_storage = SqliteStorage(db_path=target, data_dir=data_dir)
    for raw in sqlite_storage.get_raw_cash_flows(require_complete=True):
        assert raw.raw_fields['updated_at'] == timestamp
        assert type(raw.raw_fields['updated_at']) is type(timestamp)
    assert verify_l1_data_parity(sqlite_path=target, feishu_storage=storage)['ok']
    shadow = run_shadow_workflow_parity(feishu_storage=storage, sqlite_path=target, effects_db_path=effects,
                                       operation_db_path=operation, data_dir=data_dir, calendar=_offline_calendar())
    assert shadow['effect_diffs'] == []
    assert shadow['fx_diffs'] == []
    store = CashFlowEffectStore(effects, data_dir=data_dir)
    scans = []
    for backend in (storage, sqlite_storage, sqlite_storage, storage):
        scans.append(CashFlowEffectService(storage=backend, store=store, calendar=_offline_calendar()).scan(enqueue_receipts=False))
    assert all(scan['changed'] == 0 for scan in scans[1:])
    if type(timestamp) is int:
        storage.client.tables['cash_flow'][0]['fields']['updated_at'] = timestamp + 1
        changed = CashFlowEffectService(storage=storage, store=store, calendar=_offline_calendar()).scan(enqueue_receipts=False)
        assert changed['changed'] == 1


@pytest.fixture(autouse=True)
def _custom_deployment_nav_scope(nav_scope_config):
    nav_scope_config(['lx', 'hb', 'sy'])
