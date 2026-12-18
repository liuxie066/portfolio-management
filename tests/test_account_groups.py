"""Offline unit & integration tests for AccountGroupService, 80-digit aggregation & NAV scheduling."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import pytest

from src.app.account_group_service import (
    AccountGroupError,
    AccountGroupService,
    derive_account_sync_mode,
)
from src.app.account_service import AccountService
from src.app.daily_nav_job_service import DailyNavJobService
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.domain.group_aggregation import (
    FORBIDDEN_COMPOSITE_KEYS,
    ValuationRow,
    aggregate_account_distribution,
    aggregate_group_holdings,
)
from src.models import AssetType, NAVHistory
from src.storage.sqlite import SqliteStorage
from src.storage.sqlite.connection import NumericDomainError


def _make_storage(tmp_path) -> SqliteStorage:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return SqliteStorage(
        db_path=data_dir / "portfolio.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )


def test_account_crud_slug_archive_confirm_and_sync_mode_derivation(tmp_path):
    storage = _make_storage(tmp_path)
    evidence = FutuSyncEvidenceStore(root=tmp_path / "data" / "futu_sync_receipts")
    svc = AccountGroupService(
        storage=storage,
        evidence_store=evidence,
        futu_profiles={"acc_futu": {"acc_id": 123}, "acc_hybrid": {"acc_id": 456}},
    )

    # Invalid slugs rejected
    for bad in ("", " Upper", "lx ", "UPPER", "-bad", "a/b"):
        with pytest.raises(AccountGroupError) as exc:
            svc.create_account(account_id=bad)
        assert exc.value.code == "INVALID_ACCOUNT_ID"
        assert exc.value.status_code == 422

    # Evidence-based sync_mode derivation (no hardcoded account names)
    res_manual = svc.create_account(account_id="acc_manual", display_name="Manual Only", start_year=2024)
    assert res_manual["account"]["sync_mode"] == "manual"
    assert res_manual["account"]["start_year"] == 2024

    res_futu = svc.create_account(account_id="acc_futu", display_name="Futu Only")
    assert res_futu["account"]["sync_mode"] == "futu_opend"

    # Duplicate rejected 409
    with pytest.raises(AccountGroupError) as dup_exc:
        svc.create_account(account_id="acc_manual")
    assert dup_exc.value.code == "ACCOUNT_ALREADY_EXISTS"
    assert dup_exc.value.status_code == 409

    # Hybrid derivation when account has Futu profile + non-Futu holding
    svc.create_account(account_id="acc_hybrid", display_name="Hybrid")
    storage.holdings.create_holding_decimal(
        account="acc_hybrid",
        broker="盈透",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity=Decimal("10"),
        currency="USD",
    )
    enriched_hybrid = svc.get_account("acc_hybrid")["account"]
    assert enriched_hybrid["derived_sync_mode"] == "hybrid"

    # Derive directly with cash_write evidence
    evidence.save_cash_write("acc_ev", {"status": "verified", "snapshot_id": "s1"})
    assert derive_account_sync_mode("acc_ev", futu_profiles={}, evidence_store=evidence) == "futu_opend"
    assert derive_account_sync_mode(
        "acc_ev",
        holding_brokers=["华泰"],
        futu_profiles={},
        evidence_store=evidence,
    ) == "hybrid"

    # Updating start_year does NOT alter existing nav_history
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 7, 20),
            account="acc_manual",
            total_value=1000.0,
            shares=1000.0,
            nav=1.0,
            details={"finality": {"status": "final"}},
        )
    )
    before_nav = storage.get_nav_history("acc_manual", days=365, fresh=True)
    svc.update_account("acc_manual", start_year=2025, notes="display only")
    after_nav = storage.get_nav_history("acc_manual", days=365, fresh=True)
    assert [(n.date, n.nav, n.shares) for n in before_nav] == [(n.date, n.nav, n.shares) for n in after_nav]

    # Archiving requires confirm=True (zero write when False)
    seq_before = storage.get_write_seq()
    with pytest.raises(AccountGroupError) as arch_exc:
        svc.update_account("acc_manual", status="archived", confirm=False)
    assert arch_exc.value.code == "CONFIRMATION_REQUIRED"
    assert storage.get_write_seq() == seq_before
    assert storage.accounts.get_account("acc_manual")["status"] == "active"

    archived = svc.update_account("acc_manual", status="archived", confirm=True)["account"]
    assert archived["status"] == "archived"


def test_account_status_nav_scheduling_and_om_v1_discovery_isolation(tmp_path, nav_scope_config):
    nav_scope_config(['active_acc', 'disabled_acc', 'archived_acc'])
    storage = _make_storage(tmp_path)
    svc = AccountGroupService(storage=storage, futu_profiles={})

    svc.create_account(account_id="active_acc")
    svc.create_account(account_id="disabled_acc", nav_enabled=False)
    svc.create_account(account_id="archived_acc")
    svc.create_account(account_id="brand_new_empty")

    for acc in ("active_acc", "disabled_acc", "archived_acc"):
        storage.holdings.create_holding_decimal(
            account=acc,
            broker="华泰",
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            quantity=Decimal("100.00"),
            currency="CNY",
        )
    svc.update_account("archived_acc", status="archived", confirm=True)

    # OM V1 list_accounts MUST NOT include pure empty newly-registered accounts rows
    acc_service = AccountService(storage=storage, default_account="active_acc")
    om_accounts = acc_service.list_accounts(include_default=False)
    assert "brand_new_empty" not in om_accounts["accounts"]
    assert set(om_accounts["accounts"]) == {"active_acc", "disabled_acc", "archived_acc"}

    # list_nav_accounts excludes archived & nav_enabled=0 and discloses excluded_accounts
    nav_discovery = acc_service.list_nav_accounts(strict_raw=True)
    assert nav_discovery["accounts"] == ["active_acc"]
    excluded_map = {item["account_id"]: item["reason"] for item in nav_discovery["excluded_accounts"]}
    assert excluded_map == {"archived_acc": "archived", "disabled_acc": "nav_disabled"}

    # DailyNavJobService explicit account skips disabled/archived unless include_disabled_accounts=True
    class _FakeCalendar:
        def default_nav_date(self, run_date=None):
            return date(2026, 7, 24)

        def explain(self, nav_date):
            return {"business_day": True, "date": nav_date.isoformat()}

    class _FakePortfolio:
        reporting_service = None
        compensation = None

    class _FakePreflight:
        def scan_global_orphans(self, **_kwargs):
            return {"success": True, "status": "ok"}

    ran_accounts: list[str] = []

    class _FakeAccountRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **_kwargs):
            ran_accounts.append(self.account)
            return {"success": True, "status": "dry_run", "account": self.account}

    job = DailyNavJobService(
        storage=storage,
        portfolio=_FakePortfolio(),
        calendar=_FakeCalendar(),
        holdings_preflight=_FakePreflight(),
        account_runner_factory=_FakeAccountRunner,
    )
    res_skip = job.run(
        accounts=["active_acc", "disabled_acc", "archived_acc"],
        nav_date=date(2026, 7, 24),
        dry_run=True,
    )
    assert res_skip["success"] is True
    statuses = {item["account"]: item["status"] for item in res_skip["items"]}
    assert statuses == {
        "active_acc": "dry_run",
        "disabled_acc": "skipped_account_disabled",
        "archived_acc": "skipped_account_disabled",
    }
    assert ran_accounts == ["active_acc"]

    # Opt-in with include_disabled_accounts=True runs disabled/archived explicitly
    ran_accounts.clear()
    res_opt_in = job.run(
        accounts=["disabled_acc", "archived_acc"],
        nav_date=date(2026, 7, 24),
        dry_run=True,
        include_disabled_accounts=True,
    )
    assert res_opt_in["success"] is True
    assert set(ran_accounts) == {"disabled_acc", "archived_acc"}


def test_account_group_crud_dedup_order_archive_reject_and_delete_mapping_only(tmp_path):
    storage = _make_storage(tmp_path)
    svc = AccountGroupService(storage=storage, futu_profiles={})

    svc.create_account(account_id="acc_b")
    svc.create_account(account_id="acc_a")
    svc.create_account(account_id="acc_arch")
    svc.update_account("acc_arch", status="archived", confirm=True)
    storage.holdings.create_holding_decimal(
        account="acc_a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity=Decimal("500.00"),
        currency="CNY",
    )

    # Order-preserving dedup
    created = svc.create_group(
        name="Family Core",
        account_ids=["acc_b", "acc_a", "acc_b"],
        description="Combined view",
    )["group"]
    assert created["account_ids"] == ["acc_b", "acc_a"]

    # Reject archived member on create and update
    with pytest.raises(AccountGroupError) as arch_err:
        svc.create_group(name="Bad Group", account_ids=["acc_a", "acc_arch"])
    assert arch_err.value.code == "ARCHIVED_ACCOUNT_NOT_ALLOWED"

    with pytest.raises(AccountGroupError) as upd_err:
        svc.update_group(created["group_id"], account_ids=["acc_a", "acc_arch"])
    assert upd_err.value.code == "ARCHIVED_ACCOUNT_NOT_ALLOWED"

    # Reject missing member
    with pytest.raises(AccountGroupError) as miss_err:
        svc.create_group(name="Ghost Group", account_ids=["does_not_exist"])
    assert miss_err.value.code == "ACCOUNT_NOT_FOUND"

    # Delete requires confirm=True and NEVER deletes underlying accounts or holdings
    with pytest.raises(AccountGroupError) as del_err:
        svc.delete_group(created["group_id"], confirm=False)
    assert del_err.value.code == "CONFIRMATION_REQUIRED"
    assert svc.get_group(created["group_id"])["group"]["group_id"] == created["group_id"]

    deleted = svc.delete_group(created["group_id"], confirm=True)
    assert deleted["deleted"] is True
    assert storage.accounts.get_account("acc_a") is not None
    assert len(storage.holdings.list_holding_decimal_rows(account="acc_a")) == 1


def test_group_aggregation_80_digit_extreme_cancellation_and_tiny_denominator():
    """Verify v7 §3.1(3) & §7 PR-4: 80-digit large product cancellation + tiny positive denominator."""
    rows = [
        ValuationRow(
            account="a1",
            broker="ibkr",
            asset_id="BIG_POS",
            asset_name="Big Pos",
            asset_type="option",
            currency="USD",
            quantity=Decimal("999999999999.999999999999"),
            cny_price=Decimal("999999999.99999999"),
            contract_multiplier=1_000_000,
        ),
        ValuationRow(
            account="a2",
            broker="ibkr",
            asset_id="BIG_NEG",
            asset_name="Big Neg",
            asset_type="option",
            currency="USD",
            quantity=Decimal("-999999999999.999999999999"),
            cny_price=Decimal("999999999.99999999"),
            contract_multiplier=1_000_000,
        ),
        ValuationRow(
            account="a3",
            broker="ibkr",
            asset_id="TINY",
            asset_name="Tiny Positive",
            asset_type="us_stock",
            currency="USD",
            quantity=Decimal("0.000000000001"),
            cny_price=Decimal("0.00000001"),
            contract_multiplier=1,
        ),
    ]
    # Must NOT raise decimal.InvalidOperation and must NOT lose cancellation precision!
    agg = aggregate_group_holdings(rows, account_ids=["a1", "a2", "a3"])
    assert agg["composite_nav_supported"] is False
    assert agg["valuation_completeness"]["status"] == "complete"
    assert agg["total_value_cny"] == "0.00"  # 10^-20 quantized to 0.01 is 0.00
    assert FORBIDDEN_COMPOSITE_KEYS.isdisjoint(agg.keys())

    # Exact tiny weight = 10^-20 / 10^-20 = 1.000000
    by_id = {h["asset_id"]: h for h in agg["holdings"]}
    assert by_id["TINY"]["weight"] == "1.000000"
    assert by_id["BIG_POS"]["weight"] is not None
    assert by_id["BIG_NEG"]["weight"] is not None
    assert Decimal(by_id["BIG_POS"]["weight"]) + Decimal(by_id["BIG_NEG"]["weight"]) == Decimal("0")


def test_group_aggregation_thirds_rounding_null_gaps_and_failed_members(tmp_path):
    # 1/3 weights round honestly to 0.333333 without fudging last item to 1.000000
    thirds = aggregate_group_holdings([
        ValuationRow(account="a1", broker="b1", asset_id="S1", asset_name="S1", asset_type="a_stock", currency="CNY", quantity=Decimal("1"), cny_price=Decimal("100")),
        ValuationRow(account="a1", broker="b1", asset_id="S2", asset_name="S2", asset_type="a_stock", currency="CNY", quantity=Decimal("1"), cny_price=Decimal("100")),
        ValuationRow(account="a1", broker="b1", asset_id="S3", asset_name="S3", asset_type="a_stock", currency="CNY", quantity=Decimal("1"), cny_price=Decimal("100")),
    ])
    weights = [h["weight"] for h in thirds["holdings"]]
    assert weights == ["0.333333", "0.333333", "0.333333"]
    assert thirds["total_value_cny"] == "300.00"

    # Cross-account same asset where one constituent is unpriced -> merged value & weight are None
    partial = aggregate_group_holdings([
        ValuationRow(account="a1", broker="b1", asset_id="AAPL", asset_name="Apple", asset_type="us_stock", currency="USD", quantity=Decimal("10"), cny_price=Decimal("100")),
        ValuationRow(account="a2", broker="b2", asset_id="AAPL", asset_name="Apple", asset_type="us_stock", currency="USD", quantity=Decimal("5"), cny_price=None, price_status="missing_price"),
        ValuationRow(account="a1", broker="b1", asset_id="CNY-CASH", asset_name="Cash", asset_type="cash", currency="CNY", quantity=Decimal("0"), cny_price=Decimal("1")),
    ])
    assert partial["priced_total_value_cny"] == "1000.00"
    assert partial["total_value_cny"] is None
    assert partial["valuation_completeness"]["status"] == "partial"
    assert partial["valuation_completeness"]["unpriced_holding_count"] == 1
    assert partial["valuation_completeness"]["missing_price_codes"] == ["AAPL"]

    by_id = {h["asset_id"]: h for h in partial["holdings"]}
    assert by_id["AAPL"]["quantity"] == "15"
    assert by_id["AAPL"]["market_value_cny"] is None
    assert by_id["AAPL"]["weight"] is None
    assert by_id["AAPL"]["valuation_status"] == "partial"
    # Breakdown preserves 0 vs null distinctly
    assert by_id["AAPL"]["breakdown"][0]["market_value_cny"] == "1000.00"
    assert by_id["AAPL"]["breakdown"][1]["market_value_cny"] is None
    assert by_id["CNY-CASH"]["market_value_cny"] == "0.00"
    assert by_id["CNY-CASH"]["weight"] is None

    # Service-level adhoc & persisted group overview: failed member + read-only zero writes
    storage = _make_storage(tmp_path)
    def _evaluator(account_id, _rows, _timeout):
        if account_id == "acc_fail":
            raise RuntimeError("price feed down")
        return {
            "rows": [
                ValuationRow(
                    account=account_id,
                    broker="盈透",
                    asset_id="CNY-CASH",
                    asset_name="Cash",
                    asset_type="cash",
                    currency="CNY",
                    quantity=Decimal("250.00"),
                    cny_price=Decimal("1"),
                )
            ]
        }

    svc = AccountGroupService(storage=storage, price_evaluator=_evaluator, futu_profiles={})
    svc.create_account(account_id="acc_ok")
    svc.create_account(account_id="acc_fail")
    grp = svc.create_group(name="Mix", account_ids=["acc_ok", "acc_fail"])["group"]

    seq_before = storage.get_write_seq()
    overview = svc.get_group_overview(grp["group_id"])
    assert overview["composite_nav_supported"] is False
    assert FORBIDDEN_COMPOSITE_KEYS.isdisjoint(overview.keys())
    assert overview["priced_total_value_cny"] == "250.00"
    assert overview["total_value_cny"] is None
    assert len(overview["valuation_completeness"]["failed_accounts"]) == 1
    assert overview["valuation_completeness"]["failed_accounts"][0]["account"] == "acc_fail"

    adhoc = svc.get_adhoc_group_overview(["acc_ok", "acc_ok"])
    assert adhoc["account_ids"] == ["acc_ok"]
    assert adhoc["total_value_cny"] == "250.00"
    assert storage.get_write_seq() == seq_before

    # Domain numeric overflow rejected
    with pytest.raises(NumericDomainError):
        aggregate_account_distribution(
            [{"account": "a1", "broker": "b1", "asset_id": "CNY-CASH", "asset_name": "Cash", "asset_type": "cash", "currency": "CNY", "quantity": "10.001", "cny_price": "1"}],
            account_id="a1",
        )


def test_finding_12_default_group_valuation_wires_real_price_fetcher_readonly(tmp_path, monkeypatch):
    """Finding #12 [Medium]: Default group evaluation invokes real PriceFetcher.fetch & fx_service.fetch_exchange_rates with zero cache writes."""
    from src.price_fetcher import PriceFetcher

    storage = _make_storage(tmp_path)
    storage.accounts.create_account(account_id="acc1", display_name="Acc 1", sync_mode="manual")
    storage.holdings.create_holding_decimal(
        account="acc1",
        broker="华泰",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity="10",
        currency="USD",
    )
    storage.holdings.create_holding_decimal(
        account="acc1",
        broker="华泰",
        asset_id="USD-CASH",
        asset_name="美元现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="USD",
    )
    storage.holdings.create_holding_decimal(
        account="acc1",
        broker="华泰",
        asset_id="MISS_SYM",
        asset_name="Missing Stock",
        asset_type=AssetType.US_STOCK,
        quantity="5",
        currency="USD",
    )

    pf = PriceFetcher(storage=storage, cache_writes=False)
    fetch_calls: list[str] = []
    fx_calls: list[int] = []

    def _fake_fetch(code, asset_name=None, **_kwargs):
        fetch_calls.append(code)
        if code == "AAPL":
            return {
                "code": "AAPL",
                "price": 200.0,
                "currency": "USD",
                "cny_price": 1440.0,
                "is_stale": False,
            }
        return None

    def _fake_fx_rates(max_retries=3, *, deadline=None):
        fx_calls.append(1)
        return {"USDCNY": 7.2, "HKDCNY": 0.92}

    monkeypatch.setattr(pf, "fetch", _fake_fetch)
    monkeypatch.setattr(pf.fx_service, "fetch_exchange_rates", _fake_fx_rates)

    svc = AccountGroupService(storage=storage, price_fetcher=pf, futu_profiles={})
    seq_before = storage.get_write_seq()

    # Partial case (AAPL + USD-CASH priced, MISS_SYM missing)
    overview = svc.get_adhoc_group_overview(["acc1"])
    assert len(fx_calls) == 1
    assert set(fetch_calls) == {"AAPL", "MISS_SYM"}
    # AAPL: 10 * 1440 = 14400.00; USD-CASH: 100 * 7.2 = 720.00 -> priced_total = 15120.00
    assert overview["priced_total_value_cny"] == "15120.00"
    assert overview["total_value_cny"] is None
    assert overview["valuation_completeness"]["status"] == "partial"
    assert overview["valuation_completeness"]["priced_holding_count"] == 2
    assert overview["valuation_completeness"]["unpriced_holding_count"] == 1
    assert overview["valuation_completeness"]["missing_price_codes"] == ["MISS_SYM"]
    assert overview["valuation_completeness"]["missing_fx_currencies"] == []
    # Strictly zero writes to SQLite / price_cache
    assert storage.get_write_seq() == seq_before
    assert storage.get_price("AAPL", allow_expired=True) is None

    # Complete case when all holdings are priced
    def _fake_fetch_all(code, asset_name=None, **_kwargs):
        if code == "AAPL":
            return {"code": "AAPL", "price": 200.0, "currency": "USD", "cny_price": 1440.0}
        if code == "MISS_SYM":
            return {"code": "MISS_SYM", "price": 10.0, "currency": "USD"}
        return None

    monkeypatch.setattr(pf, "fetch", _fake_fetch_all)
    complete = svc.get_adhoc_group_overview(["acc1"])
    # 14400 + 720 + (5 * 10 * 7.2 = 360) = 15480.00
    assert complete["total_value_cny"] == "15480.00"
    assert complete["valuation_completeness"]["status"] == "complete"
    assert storage.get_write_seq() == seq_before


def test_finding_14_cli_daily_job_include_disabled_accounts_service_and_direct_modes(
    tmp_path, monkeypatch
):
    """Finding #14 [Medium]: pm daily-job --include-disabled-accounts works in default service mode AND --no-service."""
    import io
    import json
    from contextlib import redirect_stdout
    from fastapi.testclient import TestClient

    import scripts.pm as pm
    from src.service.application import PortfolioService
    from src.service.client import PortfolioServiceClient
    from src.service.http import create_app

    storage = _make_storage(tmp_path)
    storage.accounts.create_account(
        account_id="lx", display_name="LX Disabled", sync_mode="manual", nav_enabled=False
    )

    class _StubPortfolio:
        def __init__(self, st):
            self.storage = st

    captured_runs: list[dict] = []

    class _RecordingPortfolioService(PortfolioService):
        def run_daily_nav_job(self, **kwargs):
            captured_runs.append(dict(kwargs))
            include_disabled = bool(kwargs.get("include_disabled_accounts", False))
            status = "dry_run" if include_disabled else "skipped_account_disabled"
            return {
                "success": True,
                "status": status,
                "date": "2026-07-24",
                "dry_run": True,
                "confirm": False,
                "include_disabled_accounts": include_disabled,
                "items": [{"account": "lx", "status": status}],
                "summary": {"succeeded": 1 if include_disabled else 0, "skipped": 0 if include_disabled else 1},
            }

    svc = _RecordingPortfolioService(storage=storage, portfolio=_StubPortfolio(storage))
    app = create_app(service=svc)
    http_client = TestClient(app, client=("127.0.0.1", 50000))

    # Wire PortfolioServiceClient._post to local in-process FastAPI TestClient (strictly offline!)
    posted_bodies: list[dict] = []

    def _offline_post(self, path, payload):
        posted_bodies.append(dict(payload))
        resp = http_client.post(path, json=payload)
        assert resp.status_code == 200, resp.text
        return resp.json()

    monkeypatch.setattr(PortfolioServiceClient, "_post", _offline_post)

    # 1. Default service mode WITH --include-disabled-accounts -> reaches service with True!
    out_inc = io.StringIO()
    with redirect_stdout(out_inc):
        assert pm.main([
            "daily-job",
            "--accounts", "lx",
            "--include-disabled-accounts",
            "--json",
        ]) == 0
    res_inc = json.loads(out_inc.getvalue())
    assert res_inc["status"] == "dry_run"
    assert posted_bodies[-1].get("include_disabled_accounts") is True
    assert captured_runs[-1]["include_disabled_accounts"] is True

    # 2. Default service mode WITHOUT --include-disabled-accounts -> omitted from payload, default False
    out_def = io.StringIO()
    with redirect_stdout(out_def):
        assert pm.main([
            "daily-job",
            "--accounts", "lx",
            "--json",
        ]) == 0
    res_def = json.loads(out_def.getvalue())
    assert res_def["status"] == "skipped_account_disabled"
    assert "include_disabled_accounts" not in posted_bodies[-1]
    assert captured_runs[-1]["include_disabled_accounts"] is False

    # 3. Direct --no-service mode WITH --include-disabled-accounts
    import src.service.application as app_mod

    monkeypatch.setattr(app_mod, "PortfolioService", lambda: svc)
    out_direct = io.StringIO()
    with redirect_stdout(out_direct):
        assert pm.main([
            "--no-service",
            "daily-job",
            "--accounts", "lx",
            "--include-disabled-accounts",
            "--json",
        ]) == 0
    res_direct = json.loads(out_direct.getvalue())
    assert res_direct["status"] == "dry_run"
    assert captured_runs[-1]["include_disabled_accounts"] is True


def test_r07_portfolio_service_default_readonly_price_fetcher_and_ordinary_fetcher_zero_cache_writes(
    tmp_path, monkeypatch
):
    """R07 [Medium]: Default PortfolioService wires read-only PriceFetcher/FX, and ordinary PriceFetcher performs zero cache writes."""
    from src import config
    from src.price_fetcher import PriceFetcher
    from src.pricing.fx import FxRateService
    from src.service.application import PortfolioService

    data_dir = tmp_path / "r07_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)

    storage = _make_storage(tmp_path)
    storage.accounts.create_account(account_id="acc1", display_name="Acc 1", sync_mode="manual")
    storage.holdings.create_holding_decimal(
        account="acc1",
        broker="IBKR",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity="10",
        currency="USD",
    )
    storage.holdings.create_holding_decimal(
        account="acc1",
        broker="IBKR",
        asset_id="USD-CASH",
        asset_name="美元现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="USD",
    )

    # Part 1: Default PortfolioService(storage=storage) invokes PriceFetcher.fetch & FxRateService.fetch_exchange_rates
    fetch_calls: list[str] = []
    fx_calls: list[int] = []

    def _cls_fetch(self, code, asset_name=None, **_kwargs):
        assert self.cache_writes is False
        fetch_calls.append(code)
        if code == "AAPL":
            return {
                "code": "AAPL",
                "price": 200.0,
                "currency": "USD",
                "cny_price": 1440.0,
                "is_stale": False,
            }
        return None

    def _cls_fx(self, max_retries=3, *, deadline=None):
        assert self.cache_writes is False
        fx_calls.append(1)
        return {"USDCNY": 7.2, "HKDCNY": 0.92}

    monkeypatch.setattr(PriceFetcher, "fetch", _cls_fetch)
    monkeypatch.setattr(FxRateService, "fetch_exchange_rates", _cls_fx)

    seq_before = storage.get_write_seq()
    ps = PortfolioService(storage=storage)
    overview = ps.account_group_service(futu_profiles={}).get_adhoc_group_overview(["acc1"])
    assert fetch_calls == ["AAPL"]
    assert len(fx_calls) == 1
    assert overview["valuation_completeness"]["status"] == "complete"
    assert overview["total_value_cny"] == "15120.00"
    assert storage.get_write_seq() == seq_before
    assert storage.get_price("AAPL", allow_expired=True) is None
    assert not (data_dir / "rate_cache.json").exists()

    # Missing price via default factory -> partial & zero writes
    storage.holdings.create_holding_decimal(
        account="acc1",
        broker="IBKR",
        asset_id="NO_PRICE",
        asset_name="Unpriced",
        asset_type=AssetType.US_STOCK,
        quantity="2",
        currency="USD",
    )
    seq_mid = storage.get_write_seq()
    partial = ps.account_group_service(futu_profiles={}).get_adhoc_group_overview(["acc1"])
    assert partial["valuation_completeness"]["status"] == "partial"
    assert partial["valuation_completeness"]["missing_price_codes"] == ["NO_PRICE"]
    assert partial["total_value_cny"] is None
    assert partial["priced_total_value_cny"] == "15120.00"
    assert storage.get_write_seq() == seq_mid

    # Part 2: Explicit ordinary PriceFetcher(storage=storage) (default cache_writes=True!)
    # replacing ONLY _fetch_realtime & FX provider -> ZERO price_cache / rate_cache writes & NO mutation of shared pf!
    monkeypatch.undo()
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)

    storage2 = _make_storage(tmp_path / "ord")
    storage2.accounts.create_account(account_id="acc2", display_name="Acc 2", sync_mode="manual")
    storage2.holdings.create_holding_decimal(
        account="acc2",
        broker="华泰",
        asset_id="600519",
        asset_name="贵州茅台",
        asset_type=AssetType.A_STOCK,
        quantity="2",
        currency="CNY",
    )
    storage2.holdings.create_holding_decimal(
        account="acc2",
        broker="IBKR",
        asset_id="USD-CASH",
        asset_name="美元现金",
        asset_type=AssetType.CASH,
        quantity="10.00",
        currency="USD",
    )

    pf_ordinary = PriceFetcher(storage=storage2)  # cache_writes=True by default!
    assert pf_ordinary.cache_writes is True
    assert pf_ordinary.fx_service.cache_writes is True
    monkeypatch.setattr(
        pf_ordinary,
        "_fetch_realtime",
        lambda code, asset_name, asset_type=None, deadline=None: (
            {
                "code": code,
                "name": asset_name,
                "price": 50.0,
                "currency": "CNY",
                "cny_price": 50.0,
                "source": "offline_mock",
            }
            if code == "600519"
            else None
        ),
    )
    monkeypatch.setattr(
        pf_ordinary.fx_service,
        "_fetch_from_open_er_api",
        lambda currency, deadline=None: 7.2 if currency == "USD" else 0.92,
    )

    seq2 = storage2.get_write_seq()
    # Both direct AccountGroupService AND PortfolioService(price_fetcher=pf_ordinary) stay strictly read-only!
    for ag_svc in (
        AccountGroupService(storage=storage2, price_fetcher=pf_ordinary, futu_profiles={}),
        PortfolioService(storage=storage2, price_fetcher=pf_ordinary).account_group_service(futu_profiles={}),
    ):
        ov2 = ag_svc.get_adhoc_group_overview(["acc2"])
        assert ov2["valuation_completeness"]["status"] == "complete"
        # 2 * 50 = 100.00 + 10 * 7.2 = 72.00 -> 172.00
        assert ov2["total_value_cny"] == "172.00"
        assert storage2.get_price("600519", allow_expired=True) is None
        assert storage2.get_write_seq() == seq2
        assert not (data_dir / "rate_cache.json").exists()
        # Shared instance MUST NOT be mutated!
        assert pf_ordinary.cache_writes is True
        assert pf_ordinary.fx_service.cache_writes is True
