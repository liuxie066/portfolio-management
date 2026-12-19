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
    import copy
    for rows in tables.values():
        for row in list(rows):
            if row['fields'].get('account') != 'hb':
                continue
            extra = copy.deepcopy(row)
            extra['record_id'] = 'sy_' + row['record_id']
            extra['fields']['account'] = 'sy'
            if 'flow_date' in extra['fields']:
                extra['fields']['dedup_key'] = ManualCashFlowFacts.require(
                    RawCashFlowRecord(record_id=extra['record_id'], raw_fields=extra['fields'], source='feishu')
                ).expected_dedup_key
            rows.append(extra)
    for row in tables['holdings']:
        if row['fields'].get('asset_type') != 'cash':
            row['fields']['avg_cost'] = '10.1234'
        row['fields']['updated_at'] = 1765900000123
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
        accounts=["lx", "hb", "sy"],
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

    # Every operational V1 route (13/13) + /report/full payload + 202/400/422/503 + sync confirm must pass strictly!
    summary = full_parity["l2"]["route_summary"]
    assert len({r["url"].split("?")[0] for r in summary.values() if r["url"].startswith("/api/v1/")}) == 13
    for cid, info in summary.items():
        assert info["passed"] is True, f"route {cid} failed: {info}"
        assert info["feishu_status"] == info["expected_status"]
        assert info["sqlite_status"] == info["expected_status"]
        if cid != "08b_report_full_payload":
            assert info["feishu_api_version"] == PM_API_VERSION
            assert info["sqlite_api_version"] == PM_API_VERSION

    # Explicit status checks for all key routes including 08a_report_full_v1
    assert summary["08a_report_full_v1"]["feishu_status"] == 200
    assert summary["08a_report_full_v1"]["sqlite_status"] == 200
    assert summary["11a_futu_holdings_sync_dry_run"]["feishu_status"] == 200
    assert summary["11b_futu_holdings_sync_confirm_isolated"]["feishu_status"] == 200
    assert summary["12a_futu_durable_refresh_req"]["feishu_status"] == 202
    assert summary["12b_futu_durable_refresh_dup"]["feishu_status"] == 202
    assert summary["12c_futu_durable_refresh_invalid_422"]["feishu_status"] == 422
    assert summary["12d_futu_durable_refresh_unconfigured_400"]["feishu_status"] == 400
    assert summary["12e_futu_durable_refresh_unavailable_503"]["feishu_status"] == 503
    assert summary["13a_futu_legacy_refresh_req"]["feishu_status"] == 202
    assert summary["13b_futu_legacy_refresh_invalid_422"]["feishu_status"] == 422

    # All 13 OM V1 routes (including /api/v1/report/full) pass with zero diffs and zero baseline blockers!
    assert full_parity["l2"]["failed_case_ids"] == []
    assert full_parity["l2"]["baseline_blockers"] == []
    assert full_parity["l2"]["route_diffs"] == []
    assert full_parity["l2"]["verified_case_count"] == full_parity["l2"]["route_case_count"] == 25
    assert full_parity["l2"]["ok"] is True
    assert full_parity["ok"] is True

    # Explicitly assert Scenario A skipped_existing_nav and Scenario B non-skipped real NAV calculation!
    sc_a = full_parity["l2"]["nav_scenarios"]["sqlite"]["scenario_a_existing_final"]
    assert all(item["status"] == "skipped_existing_nav" for item in sc_a["items"])

    sc_b_feishu = full_parity["l2"]["nav_scenarios"]["feishu"]["scenario_b_calculable_day"]
    sc_b_sqlite = full_parity["l2"]["nav_scenarios"]["sqlite"]["scenario_b_calculable_day"]
    assert len(sc_b_sqlite["items"]) == 3
    for item_f, item_s in zip(sc_b_feishu["items"], sc_b_sqlite["items"]):
        assert item_s["success"] is True
        assert item_s["status"] != "skipped_existing_nav"
        assert item_s["nav"] is not None
        assert item_s["shares"] is not None
        assert item_s["snapshot_plan_digest"] is not None
        assert item_f == item_s

    # Repeat against unchanged seeds, then restore all three databases to an empty directory.
    from src.storage.sqlite.backup import backup_consistent_recovery, restore_consistent_recovery
    for round_number in (2,):
        repeated = run_parity_check(
            sqlite_path=staging_sqlite, feishu_storage=feishu_storage, accounts=['lx', 'hb', 'sy'],
            as_of_month='2026-01', price_fetcher=_FrozenPriceFetcher(), calendar=frozen_cal,
            data_dir=data_dir, effects_db_path=effects_path, operation_db_path=op_path,
            existing_nav_date='2026-01-15', calculable_nav_date='2026-01-16',
            include_l2=True, include_shadow=True,
            futu_sync_service_factory=lambda _storage, _acc: _StubFutuSyncService())
        assert repeated['ok'], (round_number, repeated)
        assert repeated['l2']['verified_case_count'] == 25
    bundle = tmp_path / 'recovery'
    backup_consistent_recovery(out_dir=bundle, data_dir=data_dir, db_path=staging_sqlite,
                               effects_db_path=effects_path, operation_db_path=op_path)
    restored = tmp_path / 'restored_empty'
    restore_consistent_recovery(from_dir=bundle, target_data_dir=restored, verify_only=False, confirm=True)
    replay = run_parity_check(
        sqlite_path=restored / 'portfolio.sqlite3', feishu_storage=feishu_storage, accounts=['lx', 'hb', 'sy'],
        as_of_month='2026-01', price_fetcher=_FrozenPriceFetcher(), calendar=frozen_cal,
        data_dir=restored, effects_db_path=restored / 'cash_flow_effects.sqlite3',
        operation_db_path=restored / 'pm_operation_state.sqlite3',
        existing_nav_date='2026-01-15', calculable_nav_date='2026-01-16', include_l2=True, include_shadow=True,
        futu_sync_service_factory=lambda _storage, _acc: _StubFutuSyncService())
    assert replay['ok'], replay
    assert replay['l2']['verified_case_count'] == 25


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

    # 3. /api/v1/report/full returns 200 with object distribution={"by_type": legacy_list}, /report/full keeps list, and unpriced rows preserve null
    v1_rep_resp = client.get("/api/v1/report/full?account=hb")
    assert v1_rep_resp.status_code == 200
    assert v1_rep_resp.headers.get("X-PM-API-Version") == PM_API_VERSION
    v1_rep_body = v1_rep_resp.json()
    assert "storage_backend" not in v1_rep_body
    assert v1_rep_body["success"] is True
    assert isinstance(v1_rep_body["distribution"], dict)
    assert isinstance(v1_rep_body["top_holdings"], list)

    rep_resp = client.get("/report/full?account=hb")
    assert rep_resp.status_code == 200
    rep_body = rep_resp.json()
    assert "storage_backend" not in rep_body
    assert v1_rep_body["distribution"] == {"by_type": rep_body["distribution"]}
    unpriced_rows = [row for row in v1_rep_body["top_holdings"] if row.get("code") == "MISSING_PX"]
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


@pytest.mark.parametrize("reverse_source", [False, True])
def test_cash_flow_order_through_http_and_strict_05_parity(tmp_path, monkeypatch, reverse_source):
    import copy
    from src.maintenance import sqlite_migration as migration

    data, effects, operation, _, storage = _seed_complete_parity_env(tmp_path, monkeypatch)
    tables = copy.deepcopy(storage.client.tables)
    extra = copy.deepcopy(tables["cash_flow"][0])
    extra["record_id"] = "aa_lx_same_day"
    extra["fields"].update(amount="101", cny_amount="101",
        dedup_key=_dedup("2026-01-10", "lx", "招行", "101", "CNY"))
    tables["cash_flow"].append(extra)
    tables["cash_flow"].sort(key=lambda row: row["record_id"], reverse=reverse_source)
    storage = FeishuStorage(client=_ParityFeishuClient(tables))
    store = CashFlowEffectStore(effects, data_dir=data)
    calendar = BusinessCalendarService(holidays=())
    CashFlowEffectService(storage=storage, store=store, calendar=calendar).scan(enqueue_receipts=False)
    for effect in store.list_effects(latest_only=True):
        if effect["effect_kind"] == "cash_flow" and effect["state"] != "applied":
            store.update_effect(effect["effect_id"], state="applied", event_type="offline_order_seed")
    path = tmp_path / "order.sqlite3"
    import_feishu_to_sqlite(target_path=path, feishu_storage=storage, data_dir=data,
        effects_db_path=effects, dry_run=False, confirm=True)
    captured = {}
    original = migration._validate_and_normalize_http_payload

    def observe(payload, **kwargs):
        if kwargs.get("path", "$") == "$" and isinstance(payload, dict) and payload.get("schema_version") == "portfolio.cash_flows.v1":
            captured[kwargs["backend_name"]] = copy.deepcopy(payload)
        return original(payload, **kwargs)

    monkeypatch.setattr(migration, "_validate_and_normalize_http_payload", observe)
    result = verify_l2_parity(feishu_storage=storage, sqlite_path=path, accounts=["lx"],
        as_of_month="2026-01", data_dir=data, effects_db_path=effects, operation_db_path=operation,
        price_fetcher=_FrozenPriceFetcher(), calendar=calendar,
        existing_nav_date="2026-01-15", calculable_nav_date="2026-01-16")
    assert result["route_summary"]["05_cash_flows"]["passed"], result["route_diffs"]
    assert not any(d["case_id"] == "05_cash_flows" for d in result["route_diffs"])
    assert set(captured) == {"feishu", "sqlite"}
    expected_ids = ["aa_lx_same_day", "cf_lx_01", "cf_lx_02"]
    for body in captured.values():
        assert [row["record_id"] for row in body["records"]] == expected_ids
        assert body["row_errors"] == [] and body["account"] == "lx"
    normalized = [original(captured[name], backend_name=name) for name in ("feishu", "sqlite")]
    assert normalized[0] == normalized[1]
    reversed_body = copy.deepcopy(captured["sqlite"])
    reversed_body["records"].reverse()
    assert normalized[0] != original(reversed_body, backend_name="sqlite")


def test_finding06_cli_full_parity_check_preserves_feishu_storage_through_l1_shadow_l2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nav_scope_config,
):
    nav_scope_config(['lx', 'hb'])
    """Finding 06: both CLIs must resolve FeishuStorage once and pass it through L1, shadow, and L2."""
    from scripts import migrate_feishu_to_sqlite as standalone_cli
    from scripts import pm as pm_cli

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

    # 2. Real unpatched /api/v1/report/full passes ALL 13/13 V1 routes with 0 diffs!
    sub2 = tmp_path / "all_13_valid"
    data_dir_2, eff_2, op_2, staging_2, fs_2 = _seed_complete_parity_env(
        sub2,
        monkeypatch,
        include_trd_market=True,
    )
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

    data_dir, effects_path, op_path, staging_sqlite, feishu_storage = _seed_complete_parity_env(
        tmp_path,
        monkeypatch,
        include_trd_market=True,
    )

    # Forbid real FutuBalanceSyncService.sync_portfolio to prove default CLI path (no factory injected) never touches it!
    def _forbid_real_futu_sync(*_a: Any, **_kw: Any):
        raise AssertionError("L2 parity MUST NEVER invoke real FutuBalanceSyncService.sync_portfolio")

    monkeypatch.setattr(FutuBalanceSyncService, "sync_portfolio", _forbid_real_futu_sync)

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
    from src.maintenance.sqlite_migration import MigrationError

    data_dir, effects_path, op_path, staging_sqlite, feishu_storage = _seed_complete_parity_env(
        tmp_path,
        monkeypatch,
        include_trd_market=True,
    )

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


def test_om_v1_report_full_dual_backend_parity_multi_currency_and_empty_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Real unpatched Feishu vs SQLite HTTP parity for /api/v1/report/full on non-empty multi-currency & empty accounts."""
    data_dir, _eff, op_path, staging_sqlite, feishu_storage = _seed_complete_parity_env(
        tmp_path,
        monkeypatch,
        include_trd_market=True,
    )
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    sqlite_storage = SqliteStorage(db_path=staging_sqlite, data_dir=data_dir)
    frozen_prices = _FrozenPriceFetcher()
    monkeypatch.setattr("src.price_fetcher.PriceFetcher", lambda *_a, **_kw: frozen_prices)
    op_store = OperationStateStore(db_path=op_path, data_dir=data_dir)

    feishu_svc = PortfolioService(
        storage=feishu_storage,
        portfolio=PortfolioManager(feishu_storage, price_fetcher=frozen_prices),
        price_fetcher=frozen_prices,
        operation_state_store=op_store,
        default_account="lx",
    )
    sqlite_svc = PortfolioService(
        storage=sqlite_storage,
        portfolio=PortfolioManager(sqlite_storage, price_fetcher=frozen_prices),
        price_fetcher=frozen_prices,
        operation_state_store=op_store,
        default_account="lx",
    )
    feishu_client = TestClient(create_app(service=feishu_svc), client=("127.0.0.1", 50000))
    sqlite_client = TestClient(create_app(service=sqlite_svc), client=("127.0.0.1", 50000))

    def _strip_volatile(payload: Dict[str, Any]) -> Dict[str, Any]:
        cleaned = dict(payload)
        cleaned.pop("generated_at", None)
        cleaned.pop("retrieved_at_utc", None)
        return cleaned

    # 1. Non-empty multi-currency / multi-category account (lx: CN A-stock + US stock + CNY cash)
    f_resp = feishu_client.get("/api/v1/report/full", params={"account": "lx"})
    s_resp = sqlite_client.get("/api/v1/report/full", params={"account": "lx"})
    assert f_resp.status_code == 200
    assert s_resp.status_code == 200
    assert f_resp.headers.get("X-PM-API-Version") == PM_API_VERSION
    assert s_resp.headers.get("X-PM-API-Version") == PM_API_VERSION
    f_body = f_resp.json()
    s_body = s_resp.json()
    assert f_body["success"] is True
    assert isinstance(f_body["generated_at"], str) and f_body["generated_at"]
    assert isinstance(f_body["overview"], dict)
    assert isinstance(f_body["returns"], dict)
    assert isinstance(f_body["top_holdings"], list) and len(f_body["top_holdings"]) > 0
    assert isinstance(f_body["distribution"], dict) and len(f_body["distribution"]["by_type"]) >= 2
    assert all(
        isinstance(item, dict) and {"type", "value", "ratio"} <= set(item)
        for item in f_body["distribution"]["by_type"]
    )
    assert _strip_volatile(f_body) == _strip_volatile(s_body)

    # 2. Empty account (no holdings, no NAV) on both backends
    fe_resp = feishu_client.get("/api/v1/report/full", params={"account": "empty_acc"})
    se_resp = sqlite_client.get("/api/v1/report/full", params={"account": "empty_acc"})
    assert fe_resp.status_code == 200
    assert se_resp.status_code == 200
    assert fe_resp.headers.get("X-PM-API-Version") == PM_API_VERSION
    assert se_resp.headers.get("X-PM-API-Version") == PM_API_VERSION
    fe_body = fe_resp.json()
    se_body = se_resp.json()
    assert fe_body["success"] is True
    assert fe_body["distribution"] == {"by_type": []}
    assert fe_body["top_holdings"] == []
    assert fe_body["overview"]["total_value"] == 0
    assert "nav" not in fe_body
    assert _strip_volatile(fe_body) == _strip_volatile(se_body)

    # Both actual backends retain the legacy array and missing-price nulls.
    missing = _build_parity_dataset(include_unpriced=True)["holdings"][-1]
    feishu_storage.client.tables["holdings"].append(missing)
    from src.models import AssetType, Holding
    sqlite_storage.upsert_holding(Holding(
        asset_id="MISSING_PX", asset_name="缺价标的", asset_type=AssetType.A_STOCK,
        account="hb", quantity=100, currency="CNY", broker="招行",
    ))
    for account in ("lx", "hb", "empty_acc"):
        canonical = []
        for client in (feishu_client, sqlite_client):
            v1 = client.get("/api/v1/report/full", params={"account": account})
            legacy = client.get("/report/full", params={"account": account})
            assert v1.status_code == legacy.status_code == 200
            assert v1.json()["distribution"] == {"by_type": legacy.json()["distribution"]}
            if account == "hb":
                for body in (v1.json(), legacy.json()):
                    row = next(r for r in body["top_holdings"] if r["code"] == "MISSING_PX")
                    assert row["market_value"] is None
                    assert row["weight"] is None
            canonical.append(_strip_volatile(v1.json()))
        assert canonical[0] == canonical[1]


def test_full_report_dual_500_is_a_parity_failure(tmp_path, monkeypatch):
    from starlette.responses import JSONResponse
    from src.service import http
    data_dir, effects, operation, staging, storage = _seed_complete_parity_env(tmp_path, monkeypatch)
    original = http._public_result

    def fail_full_report(request, result, **kwargs):
        if request.url.path == "/api/v1/report/full":
            return JSONResponse(status_code=500, content={"error": "synthetic dual failure"})
        return original(request, result, **kwargs)

    monkeypatch.setattr(http, "_public_result", fail_full_report)
    result = verify_l2_parity(
        feishu_storage=storage, sqlite_path=staging, accounts=["lx", "hb"],
        as_of_month="2026-01", price_fetcher=_FrozenPriceFetcher(),
        calendar=BusinessCalendarService(holidays=()), data_dir=data_dir,
        effects_db_path=effects, operation_db_path=operation,
        existing_nav_date="2026-01-15", calculable_nav_date="2026-01-16",
        futu_sync_service_factory=lambda _s, _a: _StubFutuSyncService(),
    )
    assert result["ok"] is False
    assert "08a_report_full_v1" in result["failed_case_ids"]
    assert result["route_diffs"]
    for backend in ("feishu_status", "sqlite_status"):
        assert result["route_summary"]["08a_report_full_v1"][backend] == 500

@pytest.mark.parametrize('foreign_fx', ['valid_foreign_fx', 'zero_foreign_fx'])
def test_combined_t6_futu_options_typed_timestamps_fx_and_recovery(tmp_path, monkeypatch, foreign_fx):
    """One offline chain carries synchronized costs and option plans through recovery."""
    import copy
    from decimal import Decimal
    from types import SimpleNamespace
    from src.app.futu_balance_sync_service import FutuBalanceSyncService, FutuPortfolioSnapshot, FutuPositionSnapshot
    from src.app.futu_sync_reconciler import FutuSyncReconciler
    from src.app.holdings_nav_preflight_service import HoldingsNavPreflightService
    from src.app.holdings_reconciliation_service import HoldingsReconciliationService
    from src.app.futu_sync_evidence import FutuSyncEvidenceStore, FUTU_HOLDINGS_DIGEST_VERSION, futu_holdings_digest
    from src.storage.sqlite.backup import backup_consistent_recovery, restore_consistent_recovery
    from tests.test_feishu_to_sqlite_migration import _confirm_futu_cash_fingerprint

    monkeypatch.setenv('PM_DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('PM_CASH_FLOW_EFFECTS_CUTOVER_DATE', '2026-01-01')
    original_get = __import__('src.config', fromlist=['get']).get
    profile = {'acc_id': 12345, 'trd_env': 'REAL', 'trd_market': 'HK', 'host': '127.0.0.1', 'port': 11111}
    monkeypatch.setattr('src.config.get', lambda key, default=None: {'lx': profile} if key == 'futu.profiles' else original_get(key, default))
    data = tmp_path / 'data'
    data.mkdir()
    effects = data / 'cash_flow_effects.sqlite3'
    operation = data / 'pm_operation_state.sqlite3'
    CashFlowEffectStore.initialize(cutover_date='2026-01-01', db_path=effects, data_dir=data)
    op_store = OperationStateStore(operation, data_dir=data)
    tables = _build_parity_dataset(include_unpriced=False)
    for rows in tables.values():
        for row in list(rows):
            if row['fields'].get('account') == 'hb':
                extra = copy.deepcopy(row)
                extra['record_id'] = 'sy_' + row['record_id']
                extra['fields']['account'] = 'sy'
                if 'flow_date' in extra['fields']:
                    extra['fields']['dedup_key'] = _dedup(extra['fields']['flow_date'], 'sy', extra['fields']['broker'], extra['fields']['amount'], extra['fields']['currency'])
                rows.append(extra)
    # The original non-US/HK stock is non-Futu; source positions below own the Futu slice.
    tables['holdings'][1]['fields']['broker'] = '招行'
    if foreign_fx == 'zero_foreign_fx':
        tables['cash_flow'] = [row for row in tables['cash_flow'] if row['fields']['currency'] == 'CNY']
    else:
        extra = copy.deepcopy(tables['cash_flow'][1])
        extra['record_id'] = 'cf_hkd'
        extra['fields'].update(flow_date='2026-01-13', currency='HKD', amount='500', exchange_rate='.92', cny_amount='460')
        extra['fields']['dedup_key'] = _dedup(extra['fields']['flow_date'], 'lx', extra['fields']['broker'], '500', 'HKD')
        tables['cash_flow'].append(extra)
    for table in ('holdings', 'cash_flow', 'nav_history'):
        for index, row in enumerate(tables[table]):
            row['fields']['updated_at'] = 1765900000123 if index % 2 == 0 else 1765900000123.0

    class WireClient(_ParityFeishuClient):
        def create_record(self, table, fields):
            row = {'record_id': f'created_{table}_{len(self.tables[table])}', 'fields': dict(fields)}
            self.tables[table].append(row)
            return row
        def update_record(self, table, record_id, fields):
            for row in self.tables[table]:
                if row['record_id'] == record_id:
                    row['fields'].update(fields)
                    return row
            raise AssertionError(record_id)
        def batch_create_records(self, table, records):
            return [self.create_record(table, row['fields']) for row in records]
        def batch_update_records(self, table, records):
            return [self.update_record(table, row['record_id'], row['fields']) for row in records]

    futu_cash = copy.deepcopy(tables['holdings'][2])
    futu_cash['record_id'] = 'futu_cash_baseline'
    futu_cash['fields'].update(broker='富途', quantity='100')
    tables['holdings'].append(futu_cash)
    storage = FeishuStorage(client=WireClient(tables))
    positions = (
        FutuPositionSnapshot('FUTU', 'Futu', 'STOCK', Decimal('2'), Decimal('10.1234'), 'USD', 'US', raw_code='US.FUTU', position_side='LONG'),
        FutuPositionSnapshot('00700', 'Tencent', 'STOCK', Decimal('3'), Decimal('10.1244'), 'HKD', 'HK', raw_code='HK.00700', position_side='LONG'),
        FutuPositionSnapshot('US.AAPL260220C200000', 'US option', 'OPTION', 1, Decimal('1.2345'), 'USD', 'US', contract_multiplier=100, raw_code='US.AAPL260220C200000', position_side='LONG'),
        FutuPositionSnapshot('HK.TCH260226C600000', 'HK option', 'OPTION', 1, Decimal('2.3456'), 'HKD', 'HK', contract_multiplier=100, raw_code='HK.TCH260226C600000', position_side='LONG'),
    )
    snapshot = FutuPortfolioSnapshot(cash_by_currency={'CNY': 100, 'USD': None, 'HKD': None}, mmf=0,
        positions=positions, complete_option_markets=frozenset({'US', 'HK'}), source='offline', source_snapshot_id='combined-sync', observed_at_utc='2026-01-17T06:00:00Z')
    service = FutuBalanceSyncService(storage, provider=SimpleNamespace(fetch_portfolio=lambda: snapshot))
    synced = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert synced['success'], synced
    reconciled = FutuSyncReconciler(storage, wait=lambda _: None).reconcile(snapshot, account='lx', broker='富途')
    assert reconciled['status'] == 'trusted', reconciled
    costs = {'FUTU': Decimal('10.1234'), '00700': Decimal('10.1244')}
    for code, cost in costs.items():
        assert storage.get_holding_fresh(code, 'lx', '富途').exact_avg_cost == cost
    # Ensure synchronized rows also traverse both numeric JSON timestamp forms.
    for index, row in enumerate(storage.client.tables['holdings']):
        row['fields']['updated_at'] = 1765900000123 if index % 2 == 0 else 1765900000123.0
    for raw in storage.get_raw_cash_flows(require_complete=True):
        complete = CompletedCashFlowFacts.require(raw)
        if complete.currency != 'CNY':
            op_store.record_fx_confirmation(confirmation_id='fx-' + raw.record_id, record_id=raw.record_id,
                source_hash=cash_flow_generated_fingerprint(complete), exchange_rate=str(complete.exchange_rate),
                exchange_rate_date=complete.flow_date.isoformat(), exchange_rate_source='boc',
                exchange_rate_evidence_type='provider', cny_amount=str(complete.cny_amount), confirmation={})
    eff_store = CashFlowEffectStore(effects, data_dir=data)
    _confirm_futu_cash_fingerprint(eff_store, storage=storage, account='lx')
    CashFlowEffectService(storage=storage, store=eff_store, calendar=BusinessCalendarService(holidays=(), market_days=lambda day: {'CN': day.weekday() < 5, 'HK': day.weekday() < 5, 'US': day.weekday() < 5})).scan(enqueue_receipts=False)
    for effect in eff_store.list_effects(latest_only=True):
        if effect['effect_kind'] == 'cash_flow' and effect['state'] != 'applied':
            eff_store.update_effect(effect['effect_id'], state='applied', event_type='offline_seed')
    FutuSyncEvidenceStore(root=data / 'futu_sync_receipts').save('lx', 'combined-sync', {
        'success': True, 'account': 'lx', 'sync_run_id': 'combined-sync',
        'holdings_digest_version': FUTU_HOLDINGS_DIGEST_VERSION,
        'holdings_digest': futu_holdings_digest(storage.get_holdings(account='lx', include_empty=True)),
        'captured_at': '2026-01-17T06:00:00Z', 'synced_at_utc': '2026-01-17T06:00:00Z',
    })
    staging = tmp_path / 'combined.sqlite3'
    import_feishu_to_sqlite(target_path=staging, feishu_storage=storage, dry_run=False, confirm=True,
                            data_dir=data, effects_db_path=effects, futu_profiles={'lx': profile})
    prices = _FrozenPriceFetcher()
    prices._prices.update({
        'FUTU': {'price': 20, 'cny_price': 144, 'currency': 'USD', 'exchange_rate': 7.2, 'source': 'offline'},
        '00700': {'price': 30, 'cny_price': 27.6, 'currency': 'HKD', 'exchange_rate': .92, 'source': 'offline'},
    })
    def preflight_factory(backend):
        reconciliation = HoldingsReconciliationService(storage=backend, futu_observer=lambda account: snapshot)
        return HoldingsNavPreflightService(storage=backend, reconciliation=reconciliation)
    def closes(symbols, fact_date, **kwargs):
        assert fact_date.isoformat() == '2026-01-16'
        return {code: {'price': '3.4567'} for code in symbols}
    expected_status = 'covered_valid' if foreign_fx == 'valid_foreign_fx' else 'uncovered_zero_foreign_cash_flows'
    def check(path, directory):
        result = run_parity_check(sqlite_path=path, feishu_storage=storage, accounts=['lx', 'hb', 'sy'],
            as_of_month='2026-01', price_fetcher=prices, calendar=BusinessCalendarService(holidays=(), market_days=lambda day: {'CN': day.weekday() < 5, 'HK': day.weekday() < 5, 'US': day.weekday() < 5}),
            data_dir=directory, effects_db_path=directory / 'cash_flow_effects.sqlite3', operation_db_path=directory / 'pm_operation_state.sqlite3',
            existing_nav_date='2026-01-15', calculable_nav_date='2026-01-16', include_l2=True, include_shadow=True,
            now_utc=datetime(2026, 1, 17, 6, tzinfo=UTC), holdings_preflight_factory=preflight_factory, option_close_fetcher=closes)
        assert result['ok'], json.dumps({k: result[k] for k in ('l1', 'shadow', 'l2')}, default=str, ensure_ascii=False)
        assert result['l1']['row_diff_count'] == 0
        shadow = result['shadow']
        assert shadow['effect_diff_count'] == shadow['fx_diff_count'] == shadow['new_or_changed_vs_baseline_count'] == 0
        assert shadow['historical_fx_confirmation_count'] == (2 if foreign_fx == 'valid_foreign_fx' else 0)
        assert shadow['fx_confirmation_coverage']['source_foreign_count'] == (2 if foreign_fx == 'valid_foreign_fx' else 0)
        assert shadow['fx_confirmation_coverage']['status'] == expected_status
        assert result['coverage']['foreign_fx_covered'] is (foreign_fx == 'valid_foreign_fx')
        l2 = result['l2']
        assert l2['verified_case_count'] == l2['route_case_count'] == 25
        assert len({row['url'].split('?')[0] for row in l2['route_summary'].values() if row['url'].startswith('/api/v1/')}) == 13
        assert all(row['passed'] for row in l2['route_summary'].values())
        assert l2['nav_precheck']['scenario_b']['window_ready'] is True
        plans = l2['nav_scenarios']
        assert plans['feishu'] == plans['sqlite']
        assert [row['status'] for row in plans['sqlite']['scenario_a_existing_final']['items']] == ['skipped_existing_nav'] * 3
        for row in plans['sqlite']['scenario_b_calculable_day']['items']:
            assert row['status'] == 'dry_run'
            assert all(row[key] is not None for key in ('nav', 'shares', 'snapshot_plan_digest'))
        from datetime import date
        from src.app.snapshot_service import SnapshotService
        backend = SqliteStorage(db_path=path, data_dir=directory)
        for code, cost in costs.items():
            assert backend.get_holding_fresh(code, 'lx', '富途').exact_avg_cost == cost
        normalized = PortfolioManager(backend, price_fetcher=prices).calculate_normalized_valuation(
            account='lx', holdings=backend.get_holdings(account='lx', include_empty=True), option_nav_date=date(2026, 1, 16), option_close_now_utc=datetime(2026, 1, 17, 6, tzinfo=UTC),
            option_close_fetcher=closes, calendar=BusinessCalendarService(holidays=(), market_days=lambda day: {'CN': True, 'HK': True, 'US': True}))
        plan = SnapshotService(backend, data_dir=directory).plan_exact_set(account='lx', as_of='2026-01-16', normalized_valuation=normalized)
        for code, cost in costs.items():
            assert next(row for row in plan.desired if row.asset_id == code).exact_avg_cost == cost
        assert plan.plan_digest == next(row['snapshot_plan_digest'] for row in plans['sqlite']['scenario_b_calculable_day']['items'] if row['account'] == 'lx')
        return plans['sqlite']['scenario_b_calculable_day']
    first = check(staging, data)
    assert check(staging, data) == first
    bundle = tmp_path / 'combined_recovery'
    backup_consistent_recovery(out_dir=bundle, data_dir=data, db_path=staging, effects_db_path=effects, operation_db_path=operation)
    restored = tmp_path / 'empty_restored'
    restore_consistent_recovery(from_dir=bundle, target_data_dir=restored, verify_only=False, confirm=True)
    assert check(restored / 'portfolio.sqlite3', restored) == first


@pytest.fixture(autouse=True)
def _custom_deployment_nav_scope(nav_scope_config):
    nav_scope_config(['lx', 'hb', 'sy'])
