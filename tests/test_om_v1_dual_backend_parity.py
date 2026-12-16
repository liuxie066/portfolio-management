"""Full 13-route OM /api/v1/* dual-backend HTTP parity & non-skipped NAV verification (PR-3)."""
from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient
import pytest

from src.app.business_calendar_service import BusinessCalendarService
from src.app.cash_flow_effect_service import CashFlowEffectService
from src.app.cash_flow_effect_store import CashFlowEffectStore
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
    import_feishu_to_sqlite,
    run_parity_check,
    verify_l2_parity,
)
from src.portfolio import PortfolioManager
from src.service.application import PortfolioService
from src.service.http import PM_API_VERSION, create_app
from src.storage.sqlite.storage import SqliteStorage


@pytest.fixture(autouse=True)
def _strict_offline_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block any accidental real Feishu or Futu OpenD network access."""

    def _forbid_feishu(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("offline parity test must never instantiate real FeishuClient")

    def _forbid_opend(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("offline parity test must never connect to Futu OpenD")

    monkeypatch.setattr(FeishuClient, "__init__", _forbid_feishu)
    monkeypatch.setattr(
        BusinessCalendarService,
        "_futu_market_days",
        classmethod(lambda cls, day: {"CN": day.weekday() < 5, "HK": day.weekday() < 5, "US": day.weekday() < 5}),
    )
    import requests
    import urllib.request

    def _forbid_network(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("offline parity test must never make outbound network requests")

    monkeypatch.setattr(requests.Session, "request", _forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    try:
        import futu

        monkeypatch.setattr(futu, "OpenQuoteContext", _forbid_opend)
        monkeypatch.setattr(futu, "OpenSecTradeContext", _forbid_opend)
    except ImportError:
        pass


class _ParityFeishuClient:
    """Deterministic in-memory Feishu client for dual-backend HTTP parity."""

    def __init__(self, tables: Dict[str, List[Dict[str, Any]]]) -> None:
        self.tables = {
            name: [
                {"record_id": rec["record_id"], "fields": dict(rec["fields"])}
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
        out = []
        for rec in self.tables[table_name]:
            fields = dict(rec["fields"])
            if filter_str and not self._matches(fields, filter_str):
                continue
            if field_names is not None:
                fields = {k: v for k, v in fields.items() if k in field_names}
            out.append({"record_id": rec["record_id"], "fields": fields})
        return out

    def get_record_strict(self, table_name: str, record_id: str) -> Dict[str, Any]:
        for rec in self.tables.get(table_name, []):
            if rec["record_id"] == record_id:
                return {"record_id": rec["record_id"], "fields": dict(rec["fields"])}
        from src.feishu.errors import FeishuRecordNotFoundError

        raise FeishuRecordNotFoundError(table_name, record_id)

    @staticmethod
    def _matches(fields: Dict[str, Any], filter_str: str) -> bool:
        import re

        for clause in re.split(r"\s*(?:&&|AND)\s*", filter_str):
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


class _FrozenPriceFetcher:
    """Shared frozen offline price/FX snapshot for both backends."""

    def __init__(self) -> None:
        self._fx = {"USDCNY": 7.2, "HKDCNY": 0.92}
        self._prices = {
            "600519": {
                "price": 1600.0,
                "cny_price": 1600.0,
                "currency": "CNY",
                "name": "贵州茅台",
                "source": "stub",
            },
            "AAPL": {
                "price": 200.0,
                "cny_price": 1440.0,
                "currency": "USD",
                "exchange_rate": 7.2,
                "name": "Apple",
                "source": "stub",
            },
            "CNY-CASH": {
                "price": 1.0,
                "cny_price": 1.0,
                "currency": "CNY",
                "name": "人民币现金",
                "source": "stub",
            },
            "USD-CASH": {
                "price": 1.0,
                "cny_price": 7.2,
                "currency": "USD",
                "exchange_rate": 7.2,
                "name": "美元现金",
                "source": "stub",
            },
            # Intentionally omit "MISSING_PX" so unpriced holdings test null preservation!
        }
        self.fx_service = self

    def fetch_exchange_rates_with_evidence(self, **_kwargs: Any):
        return dict(self._fx), {
            "observed_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "sources": {"USDCNY": "stub-fx", "HKDCNY": "stub-fx"},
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
                out[code] = {**item, "fetched_at": now_iso}
        return out

    def fetch(self, code: str, **_kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.fetch_batch([code]).get(code)


class _StubFutuSyncService:
    """Offline stub for POST /api/v1/futu/holdings/sync dry-run parity."""

    def sync(
        self,
        *,
        account: str,
        dry_run: bool = True,
        confirm: bool = False,
        allow_empty_stock_snapshot: bool = False,
    ) -> Dict[str, Any]:
        return {
            "success": True,
            "account": account,
            "broker": "富途",
            "dry_run": dry_run,
            "source": "stub-futu",
            "source_snapshot_id": "snap-stub-001",
            "sync_run_id": "sync-stub-001",
            "stages": {"preview": {"to_create": 0, "to_update": 0, "to_delete": 0}},
            "positions": [],
        }


def _dedup(flow_date: str, account: str, broker: str, amount: str, currency: str) -> str:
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
    return ManualCashFlowFacts.require(raw).expected_dedup_key


def _build_parity_dataset(*, include_unpriced: bool = False) -> Dict[str, List[Dict[str, Any]]]:
    dk_lx_cny = _dedup("2026-01-10", "lx", "招行", "10000", "CNY")
    dk_lx_usd = _dedup("2026-01-12", "lx", "IBKR", "500", "USD")
    dk_hb_cny = _dedup("2026-01-10", "hb", "招行", "20000", "CNY")

    holdings = [
        {
            "record_id": "h_lx_aapl",
            "fields": {
                "asset_id": "AAPL",
                "asset_name": "Apple",
                "asset_type": "us_stock",
                "account": "lx",
                "broker": "IBKR",
                "quantity": "5",
                "avg_cost": "180",
                "contract_multiplier": None,
                "currency": "USD",
                "asset_class": "美国资产",
                "industry": "科技",
                "tag": '["美股"]',
                "created_at": "2025/01/02",
                "updated_at": "2026/01/15",
            },
        },
        {
            "record_id": "h_lx_600519",
            "fields": {
                "asset_id": "600519",
                "asset_name": "贵州茅台",
                "asset_type": "a_stock",
                "account": "lx",
                "broker": "富途",
                "quantity": "10",
                "avg_cost": "1500",
                "contract_multiplier": None,
                "currency": "CNY",
                "asset_class": "中国资产",
                "industry": "消费",
                "tag": '["核心"]',
                "created_at": "2025/01/02",
                "updated_at": "2026/01/15",
            },
        },
        {
            "record_id": "h_lx_cash",
            "fields": {
                "asset_id": "CNY-CASH",
                "asset_name": "人民币现金",
                "asset_type": "cash",
                "account": "lx",
                "broker": "招行",
                "quantity": "10000",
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
            "record_id": "h_hb_cash",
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
    ]
    if include_unpriced:
        holdings.append({
            "record_id": "h_hb_unpriced",
            "fields": {
                "asset_id": "MISSING_PX",
                "asset_name": "缺价标的",
                "asset_type": "a_stock",
                "account": "hb",
                "broker": "招行",
                "quantity": "100",
                "avg_cost": "10",
                "contract_multiplier": None,
                "currency": "CNY",
                "asset_class": "中国资产",
                "industry": "其他",
                "tag": "[]",
                "created_at": "2025/01/02",
                "updated_at": "2026/01/15",
            },
        })

    def _nav_details(acc: str, dt: str) -> str:
        return json.dumps({
            "finality": {
                "version": 1,
                "status": "final",
                "writer": "daily-nav-job",
                "write_reason": "canonical_daily_nav_job",
                "valuation_as_of": f"{dt}T16:00:00+08:00",
                "nav_date": dt,
                "run_id": f"run-{acc}-{dt}",
            },
            "snapshot_status": "complete",
            "snapshot_persisted": True,
        }, ensure_ascii=False)

    return {
        "holdings": holdings,
        "cash_flow": [
            {
                "record_id": "cf_lx_01",
                "fields": {
                    "flow_date": "2026-01-10",
                    "account": "lx",
                    "broker": "招行",
                    "amount": "10000",
                    "currency": "CNY",
                    "flow_type": "DEPOSIT",
                    "exchange_rate": "1",
                    "cny_amount": "10000",
                    "dedup_key": dk_lx_cny,
                    "source": "manual",
                    "remark": "cny deposit",
                    "updated_at": "2026-01-10 09:00:00",
                },
            },
            {
                "record_id": "cf_lx_02",
                "fields": {
                    "flow_date": "2026-01-12",
                    "account": "lx",
                    "broker": "IBKR",
                    "amount": "500",
                    "currency": "USD",
                    "flow_type": "DEPOSIT",
                    "exchange_rate": "7.2",
                    "cny_amount": "3600",
                    "dedup_key": dk_lx_usd,
                    "source": "manual",
                    "remark": "usd deposit",
                    "updated_at": "2026-01-12 09:00:00",
                },
            },
            {
                "record_id": "cf_hb_01",
                "fields": {
                    "flow_date": "2026-01-10",
                    "account": "hb",
                    "broker": "招行",
                    "amount": "20000",
                    "currency": "CNY",
                    "flow_type": "DEPOSIT",
                    "exchange_rate": "1",
                    "cny_amount": "20000",
                    "dedup_key": dk_hb_cny,
                    "source": "manual",
                    "remark": "hb deposit",
                    "updated_at": "2026-01-10 09:00:00",
                },
            },
        ],
        "nav_history": [
            {
                "record_id": "nav_lx_20251231",
                "fields": {
                    "date": "2025-12-31",
                    "account": "lx",
                    "total_value": "30000",
                    "cash_value": "10000",
                    "stock_value": "20000",
                    "fund_value": "0",
                    "cn_stock_value": "15000",
                    "us_stock_value": "5000",
                    "hk_stock_value": "0",
                    "stock_weight": "0.666667",
                    "cash_weight": "0.333333",
                    "shares": "30000",
                    "nav": "1.000000",
                    "cash_flow": "0",
                    "share_change": "0",
                    "mtd_nav_change": "0",
                    "ytd_nav_change": "0",
                    "pnl": "0",
                    "mtd_pnl": "0",
                    "ytd_pnl": "0",
                    "details": _nav_details("lx", "2025-12-31"),
                    "updated_at": "2025-12-31 16:00:00",
                },
            },
            {
                "record_id": "nav_lx_20260115",
                "fields": {
                    "date": "2026-01-15",
                    "account": "lx",
                    "total_value": "33200",
                    "cash_value": "10000",
                    "stock_value": "23200",
                    "fund_value": "0",
                    "cn_stock_value": "16000",
                    "us_stock_value": "7200",
                    "hk_stock_value": "0",
                    "stock_weight": "0.698795",
                    "cash_weight": "0.301205",
                    "shares": "33000",
                    "nav": "1.006061",
                    "cash_flow": "0",
                    "share_change": "0",
                    "mtd_nav_change": "0.006061",
                    "ytd_nav_change": "0.006061",
                    "pnl": "200",
                    "mtd_pnl": "200",
                    "ytd_pnl": "200",
                    "details": _nav_details("lx", "2026-01-15"),
                    "updated_at": "2026-01-15 16:00:00",
                },
            },
            {
                "record_id": "nav_hb_20251231",
                "fields": {
                    "date": "2025-12-31",
                    "account": "hb",
                    "total_value": "50000",
                    "cash_value": "50000",
                    "stock_value": "0",
                    "fund_value": "0",
                    "cn_stock_value": "0",
                    "us_stock_value": "0",
                    "hk_stock_value": "0",
                    "stock_weight": "0",
                    "cash_weight": "1",
                    "shares": "50000",
                    "nav": "1.000000",
                    "cash_flow": "0",
                    "share_change": "0",
                    "mtd_nav_change": "0",
                    "ytd_nav_change": "0",
                    "pnl": "0",
                    "mtd_pnl": "0",
                    "ytd_pnl": "0",
                    "details": _nav_details("hb", "2025-12-31"),
                    "updated_at": "2025-12-31 16:00:00",
                },
            },
            {
                "record_id": "nav_hb_20260115",
                "fields": {
                    "date": "2026-01-15",
                    "account": "hb",
                    "total_value": "50000",
                    "cash_value": "50000",
                    "stock_value": "0",
                    "fund_value": "0",
                    "cn_stock_value": "0",
                    "us_stock_value": "0",
                    "hk_stock_value": "0",
                    "stock_weight": "0",
                    "cash_weight": "1",
                    "shares": "50000",
                    "nav": "1.000000",
                    "cash_flow": "0",
                    "share_change": "0",
                    "mtd_nav_change": "0",
                    "ytd_nav_change": "0",
                    "pnl": "0",
                    "mtd_pnl": "0",
                    "ytd_pnl": "0",
                    "details": _nav_details("hb", "2026-01-15"),
                    "updated_at": "2026-01-15 16:00:00",
                },
            },
        ],
        "holdings_snapshot": [
            {
                "record_id": "snap_lx_01",
                "fields": {
                    "as_of": "2026-01-15",
                    "account": "lx",
                    "asset_id": "CNY-CASH",
                    "asset_name": "人民币现金",
                    "broker": "招行",
                    "quantity": "10000",
                    "currency": "CNY",
                    "price": "1",
                    "cny_price": "1",
                    "market_value_cny": "10000",
                    "dedup_key": "2026-01-15|lx|CNY-CASH|招行",
                    "avg_cost": "1",
                    "contract_multiplier": None,
                    "source": "daily-nav-job",
                    "remark": None,
                },
            }
        ],
        "transactions": [],
    }


def test_all_13_om_v1_routes_and_dual_scenario_nav_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify 100% parity across all 13 OM /api/v1/* HTTP routes + Scenario A & B daily-job + L1 + shadow."""
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    op_path = data_dir / "pm_operation_state.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)
    op_store = OperationStateStore(db_path=op_path, data_dir=data_dir)

    tables = _build_parity_dataset(include_unpriced=False)
    feishu_storage = FeishuStorage(client=_ParityFeishuClient(tables))

    # Add valid FX confirmation for USD cash flow cf_lx_02 so Scenario B calculates cleanly!
    usd_raw = RawCashFlowRecord(
        record_id="cf_lx_02",
        raw_fields=tables["cash_flow"][1]["fields"],
        source="feishu",
    )
    usd_completed = CompletedCashFlowFacts.require(usd_raw)
    op_store.record_fx_confirmation(
        confirmation_id="fx-parity-01",
        record_id="cf_lx_02",
        source_hash=cash_flow_generated_fingerprint(usd_completed),
        exchange_rate="7.2",
        exchange_rate_date="2026-01-12",
        exchange_rate_source="boc",
        exchange_rate_evidence_type="provider",
        cny_amount="3600",
        confirmation={"note": "parity fx"},
    )

    # Pre-scan and finalize historical cash-flow effects in cash_flow_effects.sqlite3 so
    # Scenario B (2026-01-16) is completely free of pending blockers and calculates real NAV!
    eff_store = CashFlowEffectStore(effects_path, data_dir=data_dir)
    CashFlowEffectService(
        storage=feishu_storage,
        store=eff_store,
        calendar=BusinessCalendarService(holidays=()),
    ).scan(enqueue_receipts=False)
    for eff in eff_store.list_effects(latest_only=True):
        if eff["effect_kind"] == "cash_flow" and eff["state"] != "applied":
            eff_store.update_effect(
                eff["effect_id"],
                state="applied",
                event_type="seeded_applied_for_parity",
            )

    # Ensure complete valid futu profile exists for lx (including trd_market) so durable-refresh-requests returns 202
    orig_get = __import__("src.config", fromlist=["get"]).get
    monkeypatch.setattr(
        "src.config.get",
        lambda key, default=None: (
            {"lx": {"acc_id": 12345, "trd_env": "REAL", "trd_market": "HK", "host": "127.0.0.1", "port": 11111}}
            if key == "futu.profiles"
            else orig_get(key, default)
        ),
    )

    # Seed verified Futu sync receipt for lx matching lx's Futu holdings so daily-job preflight passes!
    from src.app.futu_sync_evidence import FUTU_HOLDINGS_DIGEST_VERSION, FutuSyncEvidenceStore, futu_holdings_digest

    lx_holdings = feishu_storage.get_holdings(account="lx", include_empty=True)
    FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts").save(
        "lx",
        "sync-parity-01",
        {
            "success": True,
            "account": "lx",
            "sync_run_id": "sync-parity-01",
            "captured_at": "2026-01-16T16:00:00+08:00",
            "synced_at_utc": "2026-01-16T08:00:00Z",
            "holdings_digest_version": FUTU_HOLDINGS_DIGEST_VERSION,
            "holdings_digest": futu_holdings_digest(lx_holdings),
            "positions_count": 1,
        },
    )

    staging_sqlite = tmp_path / "parity_staging.sqlite3"
    import_feishu_to_sqlite(
        target_path=staging_sqlite,
        feishu_storage=feishu_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=effects_path,
        futu_profiles={"lx": {"acc_id": 12345}},
    )

    frozen_prices = _FrozenPriceFetcher()
    frozen_cal = BusinessCalendarService(holidays=())

    full_parity = run_parity_check(
        sqlite_path=staging_sqlite,
        feishu_storage=feishu_storage,
        accounts=["lx", "hb"],
        as_of_month="2026-01",
        price_fetcher=frozen_prices,
        calendar=frozen_cal,
        data_dir=data_dir,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        existing_nav_date="2026-01-15",
        calculable_nav_date="2026-01-16",
        include_l2=True,
        include_shadow=True,
        futu_sync_service_factory=lambda _storage, _acc: _StubFutuSyncService(),
    )

    assert full_parity["l1"]["ok"] is True
    assert full_parity["l1"]["row_diff_count"] == 0
    assert full_parity["shadow"]["ok"] is True
    assert full_parity["shadow"]["effect_diff_count"] == 0
    assert full_parity["shadow"]["fx_diff_count"] == 0
    assert full_parity["l2"]["nav_diffs"] == []

    # Every operational V1 route (12/13) + /report/full payload + 202/400/422/503 + sync confirm must pass strictly!
    summary = full_parity["l2"]["route_summary"]
    for cid, info in summary.items():
        if cid == "08a_report_full_v1":
            continue
        assert info["passed"] is True, f"route {cid} failed: {info}"
        assert info["feishu_status"] == info["expected_status"]
        assert info["sqlite_status"] == info["expected_status"]
        if cid != "08b_report_full_payload":
            assert info["feishu_api_version"] == PM_API_VERSION
            assert info["sqlite_api_version"] == PM_API_VERSION

    # Explicit status checks for key routes that previously hid behind dual 400/500
    assert summary["11a_futu_holdings_sync_dry_run"]["feishu_status"] == 200
    assert summary["11b_futu_holdings_sync_confirm_isolated"]["feishu_status"] == 200
    assert summary["12a_futu_durable_refresh_req"]["feishu_status"] == 202
    assert summary["12b_futu_durable_refresh_dup"]["feishu_status"] == 202
    assert summary["12c_futu_durable_refresh_invalid_422"]["feishu_status"] == 422
    assert summary["12d_futu_durable_refresh_unconfigured_400"]["feishu_status"] == 400
    assert summary["12e_futu_durable_refresh_unavailable_503"]["feishu_status"] == 503
    assert summary["13a_futu_legacy_refresh_req"]["feishu_status"] == 202
    assert summary["13b_futu_legacy_refresh_invalid_422"]["feishu_status"] == 422

    # Unmodified baseline /api/v1/report/full returns 500 (FullReportResponse.distribution expects dict,
    # ReportQueryService returns list) -> gate MUST NOT pass dual 500 silently!
    assert full_parity["l2"]["failed_case_ids"] == ["08a_report_full_v1"]
    assert full_parity["l2"]["ok"] is False
    assert full_parity["ok"] is False
    assert len(full_parity["l2"]["baseline_blockers"]) == 1
    assert full_parity["l2"]["baseline_blockers"][0]["case_id"] == "08a_report_full_v1"
    assert summary["08a_report_full_v1"]["feishu_status"] == 500
    assert summary["08a_report_full_v1"]["sqlite_status"] == 500

    # Explicitly assert Scenario A skipped_existing_nav and Scenario B non-skipped real NAV calculation!
    sc_a = full_parity["l2"]["nav_scenarios"]["sqlite"]["scenario_a_existing_final"]
    assert all(item["status"] == "skipped_existing_nav" for item in sc_a["items"])

    sc_b_feishu = full_parity["l2"]["nav_scenarios"]["feishu"]["scenario_b_calculable_day"]
    sc_b_sqlite = full_parity["l2"]["nav_scenarios"]["sqlite"]["scenario_b_calculable_day"]
    assert len(sc_b_sqlite["items"]) == 2
    for item_f, item_s in zip(sc_b_feishu["items"], sc_b_sqlite["items"]):
        assert item_s["success"] is True
        assert item_s["status"] != "skipped_existing_nav"
        assert item_s["nav"] is not None
        assert item_s["shares"] is not None
        assert item_s["snapshot_plan_digest"] is not None
        assert item_f == item_s


def test_om_v1_non_futu_valuation_evidence_preserves_legacy_alias_and_no_unknown_v1_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify V1 compatibility invariants: pm.holdings_feishu alias kept, zero storage_backend injection."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    tables = _build_parity_dataset(include_unpriced=True)
    feishu_storage = FeishuStorage(client=_ParityFeishuClient(tables))

    staging_sqlite = tmp_path / "v1_compat.sqlite3"
    import_feishu_to_sqlite(
        target_path=staging_sqlite,
        feishu_storage=feishu_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
    )

    sqlite_storage = SqliteStorage(db_path=staging_sqlite, data_dir=data_dir)
    frozen_prices = _FrozenPriceFetcher()
    monkeypatch.setattr("src.price_fetcher.PriceFetcher", lambda *_a, **_kw: frozen_prices)
    op_store = OperationStateStore(db_path=data_dir / "pm_operation_state.sqlite3", data_dir=data_dir)
    svc = PortfolioService(
        storage=sqlite_storage,
        portfolio=PortfolioManager(sqlite_storage, price_fetcher=frozen_prices),
        price_fetcher=frozen_prices,
        operation_state_store=op_store,
        default_account="lx",
    )
    client = TestClient(create_app(service=svc), client=("127.0.0.1", 50000))

    # 1. non_futu valuation-evidence keeps pm.holdings_feishu V1 compatibility alias & no storage_backend
    resp = client.post(
        "/api/v1/analysis/valuation-evidence",
        json={"accounts": ["lx", "hb"], "holdings_scope": "non_futu"},
    )
    assert resp.status_code == 200
    assert resp.headers.get("X-PM-API-Version") == PM_API_VERSION
    body = resp.json()
    assert "storage_backend" not in body
    assert "pm.holdings_feishu" in body["freshness"]["dataset_ids"]

    # 2. /api/v1/accounts does not leak storage_backend or empty synthetic accounts
    acc_resp = client.get("/api/v1/accounts?include_default=false")
    assert acc_resp.status_code == 200
    acc_body = acc_resp.json()
    assert "storage_backend" not in acc_body
    assert acc_body["accounts"] == ["hb", "lx"]

    # 3. /report/full preserves null for unpriced top_holdings & no weights when unpriced
    rep_resp = client.get("/report/full?account=hb")
    assert rep_resp.status_code == 200
    rep_body = rep_resp.json()
    assert "storage_backend" not in rep_body
    unpriced_rows = [row for row in rep_body["top_holdings"] if row.get("code") == "MISSING_PX"]
    assert len(unpriced_rows) == 1
    assert unpriced_rows[0]["market_value"] is None
    assert unpriced_rows[0]["weight"] is None


def test_om_v1_parity_detects_missing_account_or_value_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Negative test: L2 parity catches business drift between Feishu and SQLite."""
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    op_path = data_dir / "pm_operation_state.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)
    OperationStateStore(db_path=op_path, data_dir=data_dir)

    tables = _build_parity_dataset(include_unpriced=False)
    feishu_storage = FeishuStorage(client=_ParityFeishuClient(tables))
    staging_sqlite = tmp_path / "drift.sqlite3"
    import_feishu_to_sqlite(
        target_path=staging_sqlite,
        feishu_storage=feishu_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=effects_path,
    )

    # Inject business drift in SQLite holdings quantity
    import sqlite3

    conn = sqlite3.connect(staging_sqlite)
    try:
        conn.execute("UPDATE holdings SET quantity = '99999' WHERE record_id = 'h_hb_cash'")
        conn.commit()
    finally:
        conn.close()

    l2 = verify_l2_parity(
        feishu_storage=feishu_storage,
        sqlite_path=staging_sqlite,
        accounts=["hb"],
        as_of_month="2026-01",
        price_fetcher=_FrozenPriceFetcher(),
        calendar=BusinessCalendarService(holidays=()),
        data_dir=data_dir,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        existing_nav_date="2026-01-15",
        calculable_nav_date="2026-01-16",
        futu_sync_service_factory=lambda _storage, _acc: _StubFutuSyncService(),
    )
    assert l2["ok"] is False
    assert l2["route_diff_count"] > 0
    assert "04_cash" in l2["failed_case_ids"]


# ==============================================================================
# Regression Tests for Review Findings 06, 07, 08, 09
# ==============================================================================


def _seed_complete_parity_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    include_trd_market: bool = True,
):
    """Build a complete offline parity environment with valid FX, effects, Futu receipt & staging DB."""
    from src.app.futu_sync_evidence import (
        FUTU_HOLDINGS_DIGEST_VERSION,
        FutuSyncEvidenceStore,
        futu_holdings_digest,
    )

    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    effects_path = data_dir / "cash_flow_effects.sqlite3"
    op_path = data_dir / "pm_operation_state.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=effects_path, data_dir=data_dir)
    op_store = OperationStateStore(db_path=op_path, data_dir=data_dir)

    tables = _build_parity_dataset(include_unpriced=False)
    feishu_storage = FeishuStorage(client=_ParityFeishuClient(tables))

    usd_raw = RawCashFlowRecord(
        record_id="cf_lx_02",
        raw_fields=tables["cash_flow"][1]["fields"],
        source="feishu",
    )
    usd_completed = CompletedCashFlowFacts.require(usd_raw)
    op_store.record_fx_confirmation(
        confirmation_id="fx-seed-01",
        record_id="cf_lx_02",
        source_hash=cash_flow_generated_fingerprint(usd_completed),
        exchange_rate="7.2",
        exchange_rate_date="2026-01-12",
        exchange_rate_source="boc",
        exchange_rate_evidence_type="provider",
        cny_amount="3600",
        confirmation={"note": "seed fx"},
    )

    eff_store = CashFlowEffectStore(effects_path, data_dir=data_dir)
    CashFlowEffectService(
        storage=feishu_storage,
        store=eff_store,
        calendar=BusinessCalendarService(holidays=()),
    ).scan(enqueue_receipts=False)
    for eff in eff_store.list_effects(latest_only=True):
        if eff["effect_kind"] == "cash_flow" and eff["state"] != "applied":
            eff_store.update_effect(
                eff["effect_id"],
                state="applied",
                event_type="seeded_applied",
            )

    profile: Dict[str, Any] = {
        "acc_id": 12345,
        "trd_env": "REAL",
        "host": "127.0.0.1",
        "port": 11111,
    }
    if include_trd_market:
        profile["trd_market"] = "HK"

    orig_get = __import__("src.config", fromlist=["get"]).get
    monkeypatch.setattr(
        "src.config.get",
        lambda key, default=None: (
            {"lx": dict(profile)}
            if key == "futu.profiles"
            else orig_get(key, default)
        ),
    )

    lx_holdings = feishu_storage.get_holdings(account="lx", include_empty=True)
    FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts").save(
        "lx",
        "sync-seed-01",
        {
            "success": True,
            "account": "lx",
            "sync_run_id": "sync-seed-01",
            "captured_at": "2026-01-16T16:00:00+08:00",
            "synced_at_utc": "2026-01-16T08:00:00Z",
            "holdings_digest_version": FUTU_HOLDINGS_DIGEST_VERSION,
            "holdings_digest": futu_holdings_digest(lx_holdings),
            "positions_count": 1,
        },
    )

    staging_sqlite = tmp_path / "staging.sqlite3"
    import_feishu_to_sqlite(
        target_path=staging_sqlite,
        feishu_storage=feishu_storage,
        dry_run=False,
        confirm=True,
        data_dir=data_dir,
        effects_db_path=effects_path,
        futu_profiles={"lx": dict(profile)},
    )
    return data_dir, effects_path, op_path, staging_sqlite, feishu_storage


def test_finding06_cli_full_parity_check_preserves_feishu_storage_through_l1_shadow_l2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Finding 06: both CLIs must resolve FeishuStorage once and pass it through L1, shadow, and L2."""
    from scripts import migrate_feishu_to_sqlite as standalone_cli
    from scripts import pm as pm_cli
    from src.app.report_query_service import ReportQueryService

    data_dir, effects_path, op_path, staging_sqlite, feishu_storage = _seed_complete_parity_env(
        tmp_path,
        monkeypatch,
        include_trd_market=True,
    )
    frozen_prices = _FrozenPriceFetcher()

    # Patch constructors only (no explicit feishu_storage injection) so full CLI path runs end-to-end!
    monkeypatch.setattr("src.feishu_storage.FeishuStorage", lambda *_a, **_kw: feishu_storage)
    monkeypatch.setattr("src.price_fetcher.PriceFetcher", lambda *_a, **_kw: frozen_prices)
    monkeypatch.setattr(
        BusinessCalendarService,
        "from_config",
        classmethod(lambda cls: BusinessCalendarService(holidays=())),
    )

    # Simulate contract-aligned dict distribution so full 13/13 CLI exit code 0 is also verified
    orig_full_report = ReportQueryService.full_report

    def _dict_dist_full_report(self, *args: Any, **kwargs: Any):
        res = orig_full_report(self, *args, **kwargs)
        if isinstance(res, dict) and isinstance(res.get("distribution"), list):
            res = {**res, "distribution": {"by_type": res["distribution"]}}
        return res

    monkeypatch.setattr(ReportQueryService, "full_report", _dict_dist_full_report)

    # 1. pm storage parity-check full L1 + shadow + L2 with --shadow-effects-out
    shadow_out_1 = tmp_path / "cli_pm_shadow.sqlite3"
    rc_pm = pm_cli.main([
        "storage",
        "parity-check",
        "--sqlite",
        str(staging_sqlite),
        "--accounts",
        "lx,hb",
        "--as-of-month",
        "2026-01",
        "--data-dir",
        str(data_dir),
        "--effects-db",
        str(effects_path),
        "--operation-db",
        str(op_path),
        "--existing-nav-date",
        "2026-01-15",
        "--nav-date",
        "2026-01-16",
        "--shadow-effects-out",
        str(shadow_out_1),
        "--json",
    ])
    assert rc_pm == 0
    out_pm = json.loads(capsys.readouterr().out)
    assert out_pm["ok"] is True
    assert out_pm["l1"]["ok"] is True
    assert out_pm["shadow"]["ok"] is True
    assert out_pm["l2"]["ok"] is True
    assert out_pm["coverage"]["complete_cutover_parity"] is True
    assert shadow_out_1.is_file()

    # 2. standalone scripts/migrate_feishu_to_sqlite.py parity-check full L1 + shadow + L2
    shadow_out_2 = tmp_path / "cli_standalone_shadow.sqlite3"
    rc_st = standalone_cli.main([
        "parity-check",
        "--sqlite",
        str(staging_sqlite),
        "--accounts",
        "lx,hb",
        "--as-of-month",
        "2026-01",
        "--data-dir",
        str(data_dir),
        "--effects-db",
        str(effects_path),
        "--operation-db",
        str(op_path),
        "--existing-nav-date",
        "2026-01-15",
        "--nav-date",
        "2026-01-16",
        "--shadow-effects-out",
        str(shadow_out_2),
        "--json",
    ])
    assert rc_st == 0
    out_st = json.loads(capsys.readouterr().out)
    assert out_st["ok"] is True
    assert out_st["l1"]["ok"] is True
    assert out_st["shadow"]["ok"] is True
    assert out_st["l2"]["ok"] is True
    assert shadow_out_2.is_file()


def test_finding07_parity_check_fails_closed_when_effects_op_or_nav_dates_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Finding 07: missing effects DB, missing operation DB, or missing Scenario A/B dates must fail closed."""
    from src.maintenance.sqlite_migration import MigrationError

    data_dir, effects_path, op_path, staging_sqlite, feishu_storage = _seed_complete_parity_env(
        tmp_path,
        monkeypatch,
        include_trd_market=True,
    )
    frozen_prices = _FrozenPriceFetcher()
    frozen_cal = BusinessCalendarService(holidays=())

    # 1. Missing effects DB with include_shadow=True -> MISSING_EFFECTS_DB (never success=True, shadow=None!)
    with pytest.raises(MigrationError) as exc_eff:
        run_parity_check(
            sqlite_path=staging_sqlite,
            feishu_storage=feishu_storage,
            accounts=["lx", "hb"],
            as_of_month="2026-01",
            price_fetcher=frozen_prices,
            calendar=frozen_cal,
            data_dir=data_dir,
            effects_db_path=tmp_path / "missing_effects.sqlite3",
            operation_db_path=op_path,
            existing_nav_date="2026-01-15",
            calculable_nav_date="2026-01-16",
            include_l2=True,
            include_shadow=True,
        )
    assert exc_eff.value.code == "MISSING_EFFECTS_DB"

    # 2. Missing operation DB with include_shadow=True -> MISSING_OPERATION_DB (never treated as 0 FX!)
    with pytest.raises(MigrationError) as exc_op:
        run_parity_check(
            sqlite_path=staging_sqlite,
            feishu_storage=feishu_storage,
            accounts=["lx", "hb"],
            as_of_month="2026-01",
            price_fetcher=frozen_prices,
            calendar=frozen_cal,
            data_dir=data_dir,
            effects_db_path=effects_path,
            operation_db_path=tmp_path / "missing_op.sqlite3",
            existing_nav_date="2026-01-15",
            calculable_nav_date="2026-01-16",
            include_l2=False,
            include_shadow=True,
        )
    assert exc_op.value.code == "MISSING_OPERATION_DB"

    # 3. Missing Scenario A or Scenario B dates with include_l2=True -> MISSING_NAV_SCENARIO_DATES
    for ex_dt, calc_dt in ((None, None), ("2026-01-15", None), (None, "2026-01-16"), ("2026-01-15", "2026-01-15")):
        with pytest.raises(MigrationError) as exc_dt:
            run_parity_check(
                sqlite_path=staging_sqlite,
                feishu_storage=feishu_storage,
                accounts=["lx", "hb"],
                as_of_month="2026-01",
                price_fetcher=frozen_prices,
                calendar=frozen_cal,
                data_dir=data_dir,
                effects_db_path=effects_path,
                operation_db_path=op_path,
                existing_nav_date=ex_dt,
                calculable_nav_date=calc_dt,
                include_l2=True,
                include_shadow=False,
            )
        assert exc_dt.value.code == "MISSING_NAV_SCENARIO_DATES"


def test_finding08_l2_gate_rejects_dual_400_reordered_source_rows_and_inconsistent_fetched_at(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Finding 08: L2 gate must reject dual 400 where 202 expected, reordered source_rows, and inconsistent batch fetched_at."""
    from src.app.report_query_service import ReportQueryService
    from src.maintenance.sqlite_migration import _validate_and_normalize_http_payload

    # 1. Missing trd_market -> dual 400 on 12a/12b MUST fail (never accepted as green!)
    sub1 = tmp_path / "missing_trd_market"
    data_dir_1, eff_1, op_1, staging_1, fs_1 = _seed_complete_parity_env(
        sub1,
        monkeypatch,
        include_trd_market=False,
    )
    l2_bad_profile = verify_l2_parity(
        feishu_storage=fs_1,
        sqlite_path=staging_1,
        accounts=["lx", "hb"],
        as_of_month="2026-01",
        price_fetcher=_FrozenPriceFetcher(),
        calendar=BusinessCalendarService(holidays=()),
        data_dir=data_dir_1,
        effects_db_path=eff_1,
        operation_db_path=op_1,
        existing_nav_date="2026-01-15",
        calculable_nav_date="2026-01-16",
    )
    assert l2_bad_profile["ok"] is False
    assert "12a_futu_durable_refresh_req" in l2_bad_profile["failed_case_ids"]
    assert "12b_futu_durable_refresh_dup" in l2_bad_profile["failed_case_ids"]
    assert l2_bad_profile["route_summary"]["12a_futu_durable_refresh_req"]["feishu_status"] == 400

    # 2. When /api/v1/report/full returns valid dict distribution, ALL 13/13 V1 routes pass with 0 diffs!
    sub2 = tmp_path / "all_13_valid"
    data_dir_2, eff_2, op_2, staging_2, fs_2 = _seed_complete_parity_env(
        sub2,
        monkeypatch,
        include_trd_market=True,
    )
    orig_full_report = ReportQueryService.full_report

    def _dict_dist_full_report(self, *args: Any, **kwargs: Any):
        res = orig_full_report(self, *args, **kwargs)
        if isinstance(res, dict) and isinstance(res.get("distribution"), list):
            res = {**res, "distribution": {"by_type": res["distribution"]}}
        return res

    monkeypatch.setattr(ReportQueryService, "full_report", _dict_dist_full_report)
    l2_all_ok = verify_l2_parity(
        feishu_storage=fs_2,
        sqlite_path=staging_2,
        accounts=["lx", "hb"],
        as_of_month="2026-01",
        price_fetcher=_FrozenPriceFetcher(),
        calendar=BusinessCalendarService(holidays=()),
        data_dir=data_dir_2,
        effects_db_path=eff_2,
        operation_db_path=op_2,
        existing_nav_date="2026-01-15",
        calculable_nav_date="2026-01-16",
    )
    assert l2_all_ok["ok"] is True
    assert l2_all_ok["route_diffs"] == []
    assert l2_all_ok["verified_case_count"] == l2_all_ok["route_case_count"]
    assert l2_all_ok["route_summary"]["08a_report_full_v1"]["feishu_status"] == 200
    assert l2_all_ok["route_summary"]["08a_report_full_v1"]["sqlite_status"] == 200

    # 3. Preserving source_rows order: swapped source_rows MUST produce different normalized payloads
    payload_a = {
        "scope": {"broker_inventory": {"lx": {"source": "feishu", "read_at_utc": "2026-01-16T08:00:00Z"}}},
        "account_status": [{
            "account": "lx",
            "source_rows": [
                {"record_id": "r1", "source_read_at_utc": "2026-01-16T08:00:00Z"},
                {"record_id": "r2", "source_read_at_utc": "2026-01-16T08:00:00Z"},
            ],
        }],
    }
    payload_b = {
        "scope": {"broker_inventory": {"lx": {"source": "sqlite", "read_at_utc": "2026-01-16T08:00:01Z"}}},
        "account_status": [{
            "account": "lx",
            "source_rows": [
                {"record_id": "r2", "source_read_at_utc": "2026-01-16T08:00:01Z"},
                {"record_id": "r1", "source_read_at_utc": "2026-01-16T08:00:01Z"},
            ],
        }],
    }
    norm_a = _validate_and_normalize_http_payload(payload_a, backend_name="feishu")
    norm_b = _validate_and_normalize_http_payload(payload_b, backend_name="sqlite")
    assert norm_a != norm_b

    # 4. Inconsistent fetched_at within same quotes batch MUST record a clock_issue
    inconsistent_quotes = {
        "quotes": [
            {"code": "600519", "fetched_at": "2026-01-16T08:00:00Z"},
            {"code": "AAPL", "fetched_at": "2026-01-16T08:05:00Z"},
        ]
    }
    clock_issues: List[str] = []
    _validate_and_normalize_http_payload(inconsistent_quotes, backend_name="sqlite", clock_issues=clock_issues)
    assert any("inconsistent fetched_at" in msg for msg in clock_issues)


def test_finding09_single_seed_frozen_prices_and_isolated_sync_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Finding 09: single pre-cloned seed resists mid-run live writes, prices/FX stay frozen, and real FutuBalanceSyncService is never called."""
    from src.app.futu_balance_sync_service import FutuBalanceSyncService
    from src.app.futu_sync_evidence import FutuSyncEvidenceStore
    from src.app.report_query_service import ReportQueryService

    data_dir, effects_path, op_path, staging_sqlite, feishu_storage = _seed_complete_parity_env(
        tmp_path,
        monkeypatch,
        include_trd_market=True,
    )

    # Forbid real FutuBalanceSyncService.sync_portfolio to prove default CLI path (no factory injected) never touches it!
    def _forbid_real_futu_sync(*_a: Any, **_kw: Any):
        raise AssertionError("L2 parity MUST NEVER invoke real FutuBalanceSyncService.sync_portfolio")

    monkeypatch.setattr(FutuBalanceSyncService, "sync_portfolio", _forbid_real_futu_sync)

    # Align full_report dict distribution so we can assert overall ok=True across all 13 routes
    orig_full_report = ReportQueryService.full_report

    def _dict_dist_full_report(self, *args: Any, **kwargs: Any):
        res = orig_full_report(self, *args, **kwargs)
        if isinstance(res, dict) and isinstance(res.get("distribution"), list):
            res = {**res, "distribution": {"by_type": res["distribution"]}}
        return res

    monkeypatch.setattr(ReportQueryService, "full_report", _dict_dist_full_report)

    # Mutate live data_dir & live operation_state DB DURING Feishu backend run (between Feishu and SQLite)!
    mutated = {"done": False}
    orig_get_holdings = feishu_storage.get_holdings

    def _mutating_get_holdings(*args: Any, **kwargs: Any):
        if not mutated["done"]:
            mutated["done"] = True
            # Write a brand-new live receipt + durable refresh row while parity is mid-flight
            FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts").save(
                "lx",
                "mid-run-live-receipt",
                {
                    "success": True,
                    "account": "lx",
                    "sync_run_id": "mid-run-live-receipt",
                    "captured_at": "2026-01-16T17:00:00+08:00",
                    "synced_at_utc": "2026-01-16T09:00:00Z",
                    "holdings_digest_version": "v1",
                    "holdings_digest": "0" * 64,
                    "positions_count": 99,
                },
            )
            OperationStateStore(db_path=op_path, data_dir=data_dir).accept_futu_refresh(
                account="lx",
                request_id="mid-run-live-request",
            )
        return orig_get_holdings(*args, **kwargs)

    monkeypatch.setattr(feishu_storage, "get_holdings", _mutating_get_holdings)

    # Stateful PriceFetcher that changes prices & timestamps on every call if NOT frozen!
    class _DriftingPriceFetcher(_FrozenPriceFetcher):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def fetch_batch(self, codes: List[str], **_kwargs: Any) -> Dict[str, Dict[str, Any]]:
            self.calls += 1
            base = super().fetch_batch(codes)
            for item in base.values():
                item["price"] = float(item["price"]) + self.calls * 10.0
                item["cny_price"] = float(item["cny_price"]) + self.calls * 10.0
            return base

    drifting_pf = _DriftingPriceFetcher()

    # Run WITHOUT futu_sync_service_factory (simulating CLI default)
    l2 = verify_l2_parity(
        feishu_storage=feishu_storage,
        sqlite_path=staging_sqlite,
        accounts=["lx", "hb"],
        as_of_month="2026-01",
        price_fetcher=drifting_pf,
        calendar=BusinessCalendarService(holidays=()),
        data_dir=data_dir,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        existing_nav_date="2026-01-15",
        calculable_nav_date="2026-01-16",
        futu_sync_service_factory=None,
    )
    assert mutated["done"] is True
    assert l2["ok"] is True
    assert l2["route_diffs"] == []
    assert l2["nav_diffs"] == []
    assert l2["route_summary"]["11a_futu_holdings_sync_dry_run"]["feishu_status"] == 200
    assert l2["route_summary"]["11b_futu_holdings_sync_confirm_isolated"]["feishu_status"] == 200


def test_r05_l2_freezes_shared_calendar_and_rejects_closed_or_unknown_calculable_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """R05: L2 must freeze one shared calendar snapshot, reject closed/unknown Scenario B days, and diff calendar."""
    from datetime import date as _date
    from src.app.daily_nav_job_service import DailyNavJobService
    from src.app.report_query_service import ReportQueryService
    from src.maintenance.sqlite_migration import MigrationError

    data_dir, effects_path, op_path, staging_sqlite, feishu_storage = _seed_complete_parity_env(
        tmp_path,
        monkeypatch,
        include_trd_market=True,
    )

    orig_full_report = ReportQueryService.full_report

    def _dict_dist_full_report(self, *args: Any, **kwargs: Any):
        res = orig_full_report(self, *args, **kwargs)
        if isinstance(res, dict) and isinstance(res.get("distribution"), list):
            res = {**res, "distribution": {"by_type": res["distribution"]}}
        return res

    monkeypatch.setattr(ReportQueryService, "full_report", _dict_dist_full_report)

    # 1. Counting/flipping calendar: 2026-01-16 returns OPEN on call 1, CLOSED on call 2+.
    #    Frozen shared calendar MUST query each date at most ONCE so both backends see identical open day!
    query_counts: Dict[_date, int] = {}

    def _flipping_open_then_closed(day: _date) -> Dict[str, Optional[bool]]:
        query_counts[day] = query_counts.get(day, 0) + 1
        if day == _date(2026, 1, 16) and query_counts[day] >= 2:
            return {"CN": False, "HK": False, "US": False}
        return {"CN": True, "HK": True, "US": True}

    l2_frozen = verify_l2_parity(
        feishu_storage=feishu_storage,
        sqlite_path=staging_sqlite,
        accounts=["lx", "hb"],
        as_of_month="2026-01",
        price_fetcher=_FrozenPriceFetcher(),
        calendar=BusinessCalendarService(market_days=_flipping_open_then_closed),
        data_dir=data_dir,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        existing_nav_date="2026-01-15",
        calculable_nav_date="2026-01-16",
    )
    assert l2_frozen["ok"] is True
    assert l2_frozen["nav_diffs"] == []
    assert query_counts[_date(2026, 1, 15)] == 1
    assert query_counts[_date(2026, 1, 16)] == 1
    f_scen_b = l2_frozen["nav_scenarios"]["feishu"]["scenario_b_calculable_day"]
    s_scen_b = l2_frozen["nav_scenarios"]["sqlite"]["scenario_b_calculable_day"]
    assert f_scen_b["calendar"]["business_day"] is True
    assert f_scen_b["calendar"] == s_scen_b["calendar"]
    assert all(
        item["status"] == "skipped_existing_nav"
        for item in l2_frozen["nav_scenarios"]["sqlite"]["scenario_a_existing_final"]["items"]
    )

    # 2. All-markets-closed, explicit holiday, weekend, unknown/unavailable, and closed-first flipping calendar
    #    MUST all fail closed with NON_BUSINESS_CALCULABLE_NAV_DATE (never force non-business day)!
    for label, calc_date, cal in (
        (
            "all_markets_closed",
            "2026-01-16",
            BusinessCalendarService(market_days=lambda _d: {"CN": False, "HK": False, "US": False}),
        ),
        (
            "holiday",
            "2026-01-16",
            BusinessCalendarService(holidays=("2026-01-16",)),
        ),
        (
            "weekend_saturday",
            "2026-01-17",
            BusinessCalendarService(holidays=()),
        ),
        (
            "unknown_unavailable_market",
            "2026-01-16",
            BusinessCalendarService(
                market_days=lambda d: (
                    {"CN": True, "HK": True, "US": True}
                    if d == _date(2026, 1, 15)
                    else {"CN": None, "HK": False, "US": False}
                )
            ),
        ),
        (
            "flipping_closed_first",
            "2026-01-16",
            BusinessCalendarService(
                market_days=(lambda state={"n": 0}: lambda d: (
                    {"CN": True, "HK": True, "US": True}
                    if d == _date(2026, 1, 15)
                    else (
                        state.__setitem__("n", state["n"] + 1)
                        or (
                            {"CN": False, "HK": False, "US": False}
                            if state["n"] == 1
                            else {"CN": True, "HK": True, "US": True}
                        )
                    )
                ))()
            ),
        ),
    ):
        with pytest.raises(MigrationError) as exc_closed:
            verify_l2_parity(
                feishu_storage=feishu_storage,
                sqlite_path=staging_sqlite,
                accounts=["lx", "hb"],
                as_of_month="2026-01",
                price_fetcher=_FrozenPriceFetcher(),
                calendar=cal,
                data_dir=data_dir,
                effects_db_path=effects_path,
                operation_db_path=op_path,
                existing_nav_date="2026-01-15",
                calculable_nav_date=calc_date,
            )
        assert exc_closed.value.code == "NON_BUSINESS_CALCULABLE_NAV_DATE", f"failed case={label}"

    # 3. Divergent calendar decision returned by Feishu vs SQLite job.run MUST fail L2 nav_diffs!
    orig_job_run = DailyNavJobService.run
    scen_b_calls = {"n": 0}

    def _divergent_calendar_run(self, *args: Any, **kwargs: Any):
        res = orig_job_run(self, *args, **kwargs)
        if kwargs.get("nav_date") == "2026-01-16":
            scen_b_calls["n"] += 1
            if scen_b_calls["n"] == 2:
                res = {
                    **res,
                    "calendar": {"business_day": False, "reason": "all_markets_closed", "date": "2026-01-16"},
                }
        return res

    monkeypatch.setattr(DailyNavJobService, "run", _divergent_calendar_run)
    l2_div = verify_l2_parity(
        feishu_storage=feishu_storage,
        sqlite_path=staging_sqlite,
        accounts=["lx", "hb"],
        as_of_month="2026-01",
        price_fetcher=_FrozenPriceFetcher(),
        calendar=BusinessCalendarService(holidays=()),
        data_dir=data_dir,
        effects_db_path=effects_path,
        operation_db_path=op_path,
        existing_nav_date="2026-01-15",
        calculable_nav_date="2026-01-16",
    )
    assert l2_div["ok"] is False
    assert l2_div["nav_diff_count"] >= 1
