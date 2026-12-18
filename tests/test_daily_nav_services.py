from __future__ import annotations

from datetime import date
from types import SimpleNamespace
import sys

import pytest

from src.app.account_nav_recorder_service import AccountNavRecorderService
from src.app.business_calendar_service import BusinessCalendarService
from src.app.daily_account_nav_service import DailyAccountNavService
from src.app.daily_nav_job_service import DailyNavJobService
from src.app.daily_report_payload_service import DailyReportPayloadService
from src.app.nav_initialization_service import NavInitializationService
from src.app.nav_finality import NavWriteContext
from src.domain.cash_flow_contracts import (
    CashFlowDatasetBlocker,
    CashFlowDatasetRefusal,
)
from src.domain.holdings import RawHoldingRecord
from src.domain.snapshot_contracts import NormalizedValuationSnapshot
from src.models import AssetType


def _finality(
    *,
    status: str = "final",
    writer: str = "daily-nav-job",
    nav_date: str = "2026-05-22",
):
    return {
        "version": 1,
        "status": status,
        "nav_date": nav_date,
        "valuation_as_of": None,
        "writer": writer,
        "write_reason": "test",
    }


def _nav_record(account: str = "alice", nav_date: date = date(2026, 5, 22)):
    return SimpleNamespace(
        record_id="rec_nav_1",
        date=nav_date,
        account=account,
        total_value=123.45,
        cash_value=23.45,
        stock_value=100.0,
        fund_value=0.0,
        cash_flow=0.0,
        share_change=0.0,
        pnl=1.23,
        shares=100.0,
        nav=1.2345,
        mtd_nav_change=0.01,
        ytd_nav_change=0.02,
        mtd_pnl=1.0,
        ytd_pnl=2.0,
        details={},
    )


class _CashFlowDatasetStub:
    def __init__(self, fingerprint: str):
        self.fingerprint = fingerprint

    def details(self):
        return {"financial_fingerprint": self.fingerprint}


class _PassingGlobalHoldingsPreflight:
    def scan_global_orphans(self, **_kwargs):
        return {"success": True, "status": "valid", "scope": "global"}


def _normalized(account: str) -> NormalizedValuationSnapshot:
    return NormalizedValuationSnapshot.build(
        account=account,
        rows=(),
        shares=100,
        excluded_zero_keys=(),
        source="test_fixture",
    )


def test_business_calendar_skips_weekend_and_configured_holiday():
    calendar = BusinessCalendarService(holidays=["2026-05-22"])

    assert calendar.default_nav_date(run_date="2026-05-25").isoformat() == "2026-05-21"
    assert calendar.default_nav_date(run_date="2026-05-24").isoformat() == "2026-05-21"
    assert calendar.previous_business_day(before="2026-05-23").isoformat() == "2026-05-21"
    assert calendar.explain("2026-05-23") == {
        "business_day": False,
        "reason": "weekend",
        "date": "2026-05-23",
    }
    assert calendar.explain("2026-05-22") == {
        "business_day": False,
        "reason": "holiday",
        "date": "2026-05-22",
    }
    assert calendar.is_business_day("2026-05-21") is True


def test_business_calendar_weekend_timer_run_records_friday():
    calendar = BusinessCalendarService()

    assert calendar.default_nav_date(run_date="2026-05-30").isoformat() == "2026-05-29"
    assert calendar.default_nav_date(run_date="2026-05-31").isoformat() == "2026-05-29"
    assert calendar.default_nav_date(run_date="2026-06-01").isoformat() == "2026-05-29"


def test_nav_calendar_uses_any_open_market_and_fails_closed_on_unknown():
    days = {
        "2026-09-24": {"CN": True, "HK": True, "US": True},
        "2026-09-25": {"CN": False, "HK": True, "US": True},
        "2026-10-01": {"CN": False, "HK": False, "US": True},
        "2026-10-02": {"CN": False, "HK": False, "US": False},
        "2026-10-05": {"CN": False, "HK": None, "US": False},
    }
    calendar = BusinessCalendarService(
        holidays=["2026-09-25"],
        market_days=lambda day: days[day.isoformat()],
    )

    assert calendar.default_nav_date(run_date="2026-09-26").isoformat() == "2026-09-25"
    assert calendar.explain("2026-09-25")["markets"] == days["2026-09-25"]
    assert calendar.is_business_day("2026-10-01") is True
    assert calendar.is_business_day("2026-10-02") is False
    assert calendar.is_business_day("2026-09-26") is False  # US Friday is still Friday's date label
    with pytest.raises(RuntimeError, match="trading calendar unavailable"):
        calendar.is_business_day("2026-10-05")


def test_force_non_business_day_cannot_override_unknown_calendar():
    calendar = BusinessCalendarService(
        market_days=lambda _day: {"CN": False, "HK": None, "US": False},
    )
    job = DailyNavJobService(storage=object(), portfolio=object(), calendar=calendar)

    with pytest.raises(RuntimeError, match="trading calendar unavailable"):
        job.run(nav_date="2026-10-05", force_non_business_day=True,
                dry_run=False, confirm=True)


@pytest.mark.parametrize("dry_run", [False, True])
def test_final_daily_nav_accepts_current_snapshot_and_keeps_observation_time(dry_run):
    snapshot = {
        "valuation": SimpleNamespace(warnings=[]),
        "normalized_valuation": _normalized("alice"),
        "snapshot_time": "2026-09-29T08:12:00+08:00",
    }
    writes = []

    class Read:
        def build_snapshot(self, **_kwargs):
            return snapshot

    class Portfolio:
        def build_cash_flow_dataset(self, **_kwargs):
            return _CashFlowDatasetStub("fingerprint")

        def record_nav(self, *_args, **kwargs):
            writes.append(kwargs)
            return _nav_record(nav_date=date(2026, 9, 28))

    result = AccountNavRecorderService(
        account="alice",
        storage=SimpleNamespace(),
        portfolio=Portfolio(),
        read_service=Read(),
    ).record(
        nav_date="2026-09-28",
        dry_run=dry_run,
        confirm=not dry_run,
        nav_write_context=NavWriteContext(
            status="final",
            writer="daily-nav-job",
            write_reason="canonical_daily_nav_job",
            nav_date=date(2026, 9, 28),
        ),
    )

    assert result["success"] is True
    assert result["status"] == ("dry_run" if dry_run else "recorded")
    assert result["date"] == "2026-09-28"
    assert result["nav_result"]["snapshot_time"] == "2026-09-29T08:12:00+08:00"
    assert len(writes) == 1
    assert writes[0]["dry_run"] is dry_run
    assert writes[0]["nav_write_context"].status == "final"
    assert writes[0]["nav_write_context"].valuation_as_of == "2026-09-29T08:12:00+08:00"
    assert writes[0]["snapshot_write_authority"].as_of == "2026-09-28"


def test_nav_calendar_reads_futu_market_days_and_closes_context(monkeypatch):
    calls = []

    class FakeContext:
        def request_trading_days(self, *, market, start, end):
            calls.append((market, start, end))
            return (-1, "unavailable") if market == "CN" else (
                0,
                [{"time": start, "trade_date_type": "WHOLE"}] if market == "HK" else [],
            )

        def close(self):
            calls.append("closed")

    fake_sdk = SimpleNamespace(
        OpenQuoteContext=lambda **_kwargs: FakeContext(),
        TradeDateMarket=SimpleNamespace(CN="CN", HK="HK", US="US"),
        RET_OK=0,
    )
    monkeypatch.setitem(sys.modules, "futu", fake_sdk)
    calendar = BusinessCalendarService.from_config()

    assert calendar.explain("2026-09-25")["markets"] == {
        "CN": None,
        "HK": True,
        "US": False,
    }
    assert calendar.is_business_day("2026-09-25") is True
    assert len(calls) == 8  # fresh evidence on each check, including context close


@pytest.mark.parametrize(
    "bad_row",
    [
        {"time": "2026-09-24", "trade_date_type": "WHOLE"},
        {"time": "2026-09-25"},
        {"time": "2026-09-25", "trade_date_type": "UNKNOWN"},
    ],
)
def test_nav_calendar_rejects_malformed_futu_days(monkeypatch, bad_row):
    class FakeContext:
        def request_trading_days(self, *, market, start, end):
            return (0, [bad_row] if market == "HK" else [])

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(
        OpenQuoteContext=lambda **_kwargs: FakeContext(),
        TradeDateMarket=SimpleNamespace(CN="CN", HK="HK", US="US"),
        RET_OK=0,
    ))

    with pytest.raises(RuntimeError, match="trading calendar unavailable"):
        BusinessCalendarService.from_config().is_business_day("2026-09-25")


def test_daily_account_nav_service_reuses_one_snapshot_and_respects_nav_date():
    calls = []
    run_pool = object()
    valuation = SimpleNamespace(warnings=[])
    snapshot = {
        "valuation": valuation,
        "normalized_valuation": _normalized("alice"),
        "snapshot_time": "2026-05-22T18:00:00",
    }
    nav_record = _nav_record()
    dataset = _CashFlowDatasetStub("daily-dataset")

    class FakeReadService:
        def build_snapshot(self, **kwargs):
            calls.append(("build_snapshot", kwargs))
            return snapshot

        def get_distribution(self, **kwargs):
            calls.append(("get_distribution", kwargs.get("holdings_data") is snapshot))
            return {"success": True, "total_value": 123.45}

    class FakePortfolio:
        reporting_service = object()

        def build_cash_flow_dataset(self, **kwargs):
            calls.append(("build_cash_flow_dataset", kwargs))
            return dataset

        def record_nav(self, *args, **kwargs):
            calls.append(("record_nav", args, kwargs))
            return nav_record

    class FakeStorage:
        def get_nav_history(self, account, days):
            calls.append(("get_nav_history", account, days))
            return []

    result = DailyAccountNavService(
        account="alice",
        storage=FakeStorage(),
        portfolio=FakePortfolio(),
        read_service=FakeReadService(),
    ).run(
        nav_date="2026-05-22",
        price_timeout=7,
        dry_run=False,
        confirm=True,
        overwrite_existing=False,
        use_bulk_persist=True,
        run_id="run-daily-1",
        run_quote_pool=run_pool,
    )

    assert result["success"] is True
    assert result["date"] == "2026-05-22"
    assert result["nav_result"]["nav"] == 1.2345
    assert calls[0] == (
        "build_snapshot",
        {"price_timeout_seconds": 7, "run_quote_pool": run_pool},
    )
    assert calls[1] == (
        "build_cash_flow_dataset",
        {
            "account": "alice",
            "nav_date": date(2026, 5, 22),
            "run_id": "run-daily-1",
        },
    )
    record_call = next(call for call in calls if call[0] == "record_nav")
    assert record_call[1] == ("alice",)
    assert record_call[2]["valuation"] is valuation
    assert record_call[2]["nav_date"] == date(2026, 5, 22)
    assert record_call[2]["dry_run"] is False
    assert record_call[2]["overwrite_existing"] is False
    assert record_call[2]["cash_flow_dataset"] is dataset
    authority = record_call[2]["snapshot_write_authority"]
    assert authority.account == "alice"
    assert authority.run_id == "run-daily-1"
    assert authority.confirmed is True
    context = record_call[2]["nav_write_context"]
    assert context.status == "manual"
    assert context.writer == "daily-report"
    assert context.nav_date == date(2026, 5, 22)
    assert context.valuation_as_of == "2026-05-22T18:00:00"
    assert context.run_id == "run-daily-1"
    assert ("get_distribution", True) in calls
    assert result["report"]["date"] == "2026-05-22"


def test_account_nav_recorder_records_nav_without_report_reads():
    calls = []
    valuation = SimpleNamespace(warnings=["price warning"])
    snapshot = {
        "valuation": valuation,
        "normalized_valuation": _normalized("alice"),
        "snapshot_time": "2026-05-22T18:00:00",
    }
    nav_record = _nav_record()
    dataset = _CashFlowDatasetStub("recorder-dataset")

    class FakeReadService:
        def build_snapshot(self, **kwargs):
            calls.append(("build_snapshot", kwargs))
            return snapshot

        def get_distribution(self, **_kwargs):
            raise AssertionError("recorder should not build report distribution")

    class FakePortfolio:
        def build_cash_flow_dataset(self, **kwargs):
            calls.append(("build_cash_flow_dataset", kwargs))
            return dataset

        def record_nav(self, *args, **kwargs):
            calls.append(("record_nav", args, kwargs))
            return nav_record

    class FakeStorage:
        def get_nav_history(self, *_args, **_kwargs):
            raise AssertionError("recorder should not read nav history")

    result = AccountNavRecorderService(
        account="alice",
        storage=FakeStorage(),
        portfolio=FakePortfolio(),
        read_service=FakeReadService(),
    ).record(
        nav_date="2026-05-22",
        price_timeout=7,
        dry_run=False,
        confirm=True,
        overwrite_existing=False,
        use_bulk_persist=True,
        run_id="run-recorder-1",
    )

    assert result["success"] is True
    assert result["snapshot"] is snapshot
    assert result["nav_record"] is nav_record
    assert result["nav_result"]["warnings"] == ["price warning"]
    assert calls[0] == ("build_snapshot", {"price_timeout_seconds": 7})
    assert calls[1][0] == "build_cash_flow_dataset"
    record_call = calls[2]
    assert record_call[0] == "record_nav"
    assert record_call[1] == ("alice",)
    assert record_call[2]["valuation"] is valuation
    assert record_call[2]["nav_date"] == date(2026, 5, 22)
    assert record_call[2]["dry_run"] is False
    assert record_call[2]["overwrite_existing"] is False
    assert record_call[2]["use_bulk_persist"] is True
    assert record_call[2]["cash_flow_dataset"] is dataset
    context = record_call[2]["nav_write_context"]
    assert context.status == "manual"
    assert context.writer == "nav-record"
    assert context.valuation_as_of == "2026-05-22T18:00:00"
    assert context.run_id == "run-recorder-1"
    assert result["stage_timings"].keys() == {"snapshot_ms", "record_nav_ms"}


def test_account_nav_recorder_preserves_structured_cash_flow_refusal():
    snapshot = {
        "valuation": SimpleNamespace(warnings=[]),
        "normalized_valuation": _normalized("lx"),
        "snapshot_time": "2026-08-14T08:00:00",
    }
    blocker = CashFlowDatasetBlocker(
        reason_code="EFFECT_GATE_BLOCKED",
        message="cash-flow holding effects are unresolved",
        details={
            "gate": {
                "blockers": [{
                    "effect_id": "cfe_pending",
                    "effect_kind": "cash_flow",
                    "state": "pending",
                    "record_id": "cf_1",
                    "flow_date": "2026-08-13",
                    "broker": "平安证券",
                    "currency": "CNY",
                    "signed_amount": "1000.00",
                    "last_error": None,
                }]
            }
        },
    )
    refusal = CashFlowDatasetRefusal(
        reason_code="CASH_FLOW_DATASET_BLOCKED",
        message="NAV 写入拒绝：cash-flow dataset has blockers: diagnostic",
        blockers=(blocker,),
    )

    class FakeReadService:
        @staticmethod
        def build_snapshot(**_kwargs):
            return snapshot

    class FakePortfolio:
        @staticmethod
        def build_cash_flow_dataset(**_kwargs):
            return _CashFlowDatasetStub("blocked-dataset")

        @staticmethod
        def record_nav(*_args, **_kwargs):
            raise refusal

    result = AccountNavRecorderService(
        account="lx",
        storage=SimpleNamespace(),
        portfolio=FakePortfolio(),
        read_service=FakeReadService(),
    ).record(
        nav_date="2026-08-13",
        dry_run=False,
        confirm=True,
        run_id="daily-nav-job-blocked",
    )

    assert result["success"] is False
    assert result["error"] == str(refusal)
    assert result["failure"] == {
        "code": "CASH_FLOW_DATASET_BLOCKED",
        "blockers": [blocker.as_dict()],
        "exception_type": "CashFlowDatasetRefusal",
        "first_error_category": "cash_flow_dataset_blocked",
        "first_error_market": None,
        "missing_price_count": 0,
        "final_error_category": "cash_flow_dataset_blocked",
    }
    assert result["run_id"] == "daily-nav-job-blocked"


def test_account_nav_recorder_syncs_futu_before_snapshot_and_passes_run_pool(monkeypatch):
    calls = []
    run_pool = object()
    snapshot = {
        "valuation": SimpleNamespace(warnings=[]),
        "normalized_valuation": _normalized("lx"),
        "snapshot_time": "2026-05-22T18:00:00",
    }
    dataset = _CashFlowDatasetStub("futu-dataset")

    class FakeSyncService:
        def __init__(self, _storage):
            pass

        def sync_cash_and_mmf(self, **kwargs):
            calls.append(("futu_sync", kwargs))
            return {"success": True}

    class FakeReadService:
        def build_snapshot(self, **kwargs):
            calls.append(("build_snapshot", kwargs))
            return snapshot

    class FakePortfolio:
        def build_cash_flow_dataset(self, **kwargs):
            calls.append(("build_cash_flow_dataset", kwargs))
            return dataset

        def record_nav(self, *_args, **_kwargs):
            return _nav_record()

    monkeypatch.setattr("src.app.FutuBalanceSyncService", FakeSyncService)
    result = AccountNavRecorderService(
        account="lx",
        storage=SimpleNamespace(),
        portfolio=FakePortfolio(),
        read_service=FakeReadService(),
    ).record(
        nav_date="2026-05-22",
        dry_run=True,
        sync_futu_cash_mmf=True,
        run_quote_pool=run_pool,
    )

    assert result["success"] is True
    assert calls == [
        ("futu_sync", {"account": "lx", "dry_run": True}),
        ("build_snapshot", {"price_timeout_seconds": 30, "run_quote_pool": run_pool}),
        (
            "build_cash_flow_dataset",
            {
                "account": "lx",
                "nav_date": date(2026, 5, 22),
                "run_id": result["run_id"],
            },
        ),
    ]


def test_nav_initialization_service_initializes_empty_account():
    calls = []
    valuation = SimpleNamespace(
        total_value_cny=1000.0,
        warnings=[],
    )
    snapshot = {
        "valuation": valuation,
        "normalized_valuation": _normalized("alice"),
        "snapshot_time": "2026-05-22T18:00:00",
    }
    nav_record = SimpleNamespace(
        nav=1.0,
        shares=1000.0,
        total_value=1000.0,
        cash_value=100.0,
        stock_value=900.0,
        fund_value=0.0,
        details={},
    )
    dataset = _CashFlowDatasetStub("init-dataset")

    class FakeStorage:
        def get_nav_history(self, account, days):
            calls.append(("get_nav_history", account, days))
            return []

    class FakeReadService:
        def build_snapshot(self, **kwargs):
            calls.append(("build_snapshot", kwargs))
            return snapshot

    class FakePortfolio:
        def build_cash_flow_dataset(self, **kwargs):
            calls.append(("build_cash_flow_dataset", kwargs))
            return dataset

        def record_nav(self, *args, **kwargs):
            calls.append(("record_nav", args, kwargs))
            return nav_record

    result = NavInitializationService(
        account="alice",
        storage=FakeStorage(),
        portfolio=FakePortfolio(),
        read_service=FakeReadService(),
    ).init_nav_history(
        date_str="2026-05-22",
        price_timeout=7,
        dry_run=False,
        confirm=True,
        use_bulk_persist=True,
    )

    assert result["success"] is True
    assert result["account"] == "alice"
    assert result["date"] == "2026-05-22"
    assert result["dry_run"] is False
    assert calls[0] == ("get_nav_history", "alice", 9999)
    assert calls[1] == (
        "build_cash_flow_dataset",
        {
            "account": "alice",
            "nav_date": date(2026, 5, 22),
            "run_id": result["run_id"],
        },
    )
    assert calls[2] == ("build_snapshot", {"price_timeout_seconds": 7})
    assert calls[3][0] == "record_nav"
    assert calls[3][1] == ("alice",)
    assert calls[3][2]["nav_date"] == date(2026, 5, 22)
    assert calls[3][2]["dry_run"] is False
    assert calls[3][2]["use_bulk_persist"] is True
    assert calls[3][2]["cash_flow_dataset"] is dataset
    context = calls[3][2]["nav_write_context"]
    assert context.status == "initial"
    assert context.writer == "init-nav"
    assert context.nav_date == date(2026, 5, 22)
    assert context.valuation_as_of == "2026-05-22T18:00:00"


@pytest.mark.parametrize(
    ("dry_run", "details", "expected_success", "expected_status"),
    [
        (
            True,
            {
                "snapshot_persisted": False,
                "snapshot_status": "planned",
                "snapshot_preview": {"to_create": 1},
            },
            True,
            None,
        ),
        (
            False,
            {
                "snapshot_persisted": False,
                "snapshot_status": "failed",
                "snapshot_error": "snapshot readback stale",
                "snapshot_task_id": "repair-init",
                "snapshot_retry_command": (
                    "pm compensation retry --task-id repair-init --confirm"
                ),
            },
            False,
            "partial",
        ),
    ],
)
def test_nav_initialization_classifies_snapshot_preview_and_partial(
    dry_run,
    details,
    expected_success,
    expected_status,
):
    valuation = SimpleNamespace(total_value_cny=1000.0, warnings=[])
    nav_record = SimpleNamespace(
        nav=1.0,
        shares=1000.0,
        total_value=1000.0,
        cash_value=100.0,
        stock_value=900.0,
        fund_value=0.0,
        details=details,
    )

    class FakeStorage:
        @staticmethod
        def get_nav_history(_account, days):
            assert days == 9999
            return []

    class FakeReadService:
        @staticmethod
        def build_snapshot(**_kwargs):
            return {
                "valuation": valuation,
                "normalized_valuation": _normalized("alice"),
                "snapshot_time": "2026-05-22T18:00:00",
            }

    class FakePortfolio:
        @staticmethod
        def build_cash_flow_dataset(**_kwargs):
            return _CashFlowDatasetStub("init-dataset")

        @staticmethod
        def record_nav(*_args, **_kwargs):
            return nav_record

    result = NavInitializationService(
        account="alice",
        storage=FakeStorage(),
        portfolio=FakePortfolio(),
        read_service=FakeReadService(),
    ).init_nav_history(
        date_str="2026-05-22",
        dry_run=dry_run,
        confirm=not dry_run,
    )

    assert result["success"] is expected_success
    if expected_status is None:
        assert "status" not in result
        assert "snapshot_error" not in result
    else:
        assert result["status"] == expected_status
        assert result["task_id"] == "repair-init"
        assert "repair-init" in result["retry_command"]


def test_daily_report_payload_service_uses_existing_snapshot_and_nav_record():
    calls = []
    snapshot = {"valuation": SimpleNamespace(), "snapshot_time": "2026-05-22T18:00:00"}
    nav_record = _nav_record()
    nav_result = {"success": True, "date": "2026-05-22", "run_id": "run-payload-1", "nav": 1.2345}

    class FakeStorage:
        def get_nav_history(self, account, days):
            calls.append(("get_nav_history", account, days))
            return [nav_record]

    class FakeReadService:
        def build_snapshot(self, **_kwargs):
            raise AssertionError("payload builder should not refetch prices")

        def get_distribution(self, **kwargs):
            calls.append(("get_distribution", kwargs.get("holdings_data") is snapshot))
            return {"success": True, "total_value": 123.45}

    result = DailyReportPayloadService(
        account="alice",
        storage=FakeStorage(),
        portfolio=SimpleNamespace(),
        read_service=FakeReadService(),
    ).build(
        snapshot=snapshot,
        nav_record=nav_record,
        nav_result=nav_result,
        price_timeout=7,
        run_id="run-payload-1",
    )

    assert result["success"] is True
    assert result["distribution"]["total_value"] == 123.45
    assert result["report"]["run_id"] == "run-payload-1"
    assert result["nav_snapshot"]["latest"]["date"] == "2026-05-22"
    assert ("get_nav_history", "alice", 9999) in calls
    assert ("get_distribution", True) in calls
    assert result["report"]["report_type"] == "日报"
    assert result["report"]["date"] == "2026-05-22"
    assert result["stage_timings"].keys() == {"navs_all_ms", "generate_report_ms", "get_nav_ms"}


def test_daily_report_payload_service_uses_dry_run_nav_record_for_recent_snapshot():
    old_nav = _nav_record(nav_date=date(2026, 5, 18))
    nav_record = _nav_record(nav_date=date(2026, 5, 22))
    snapshot = {"valuation": SimpleNamespace(), "snapshot_time": "2026-05-22T18:00:00"}

    class FakeStorage:
        def get_nav_history(self, account, days):
            return [old_nav]

    class FakeReadService:
        def get_distribution(self, **_kwargs):
            return {"success": True, "total_value": 123.45}

    result = DailyReportPayloadService(
        account="alice",
        storage=FakeStorage(),
        portfolio=SimpleNamespace(),
        read_service=FakeReadService(),
    ).build(
        snapshot=snapshot,
        nav_record=nav_record,
        nav_result={"success": True, "date": "2026-05-22", "run_id": "run-payload-dry"},
        run_id="run-payload-dry",
    )

    assert result["success"] is True
    assert result["nav_snapshot"]["latest"]["date"] == "2026-05-22"
    assert [row["date"] for row in result["nav_snapshot"]["history"]] == ["2026-05-18", "2026-05-22"]


def test_daily_account_nav_service_returns_failure_when_payload_stage_raises():
    valuation = SimpleNamespace(warnings=[])
    snapshot = {
        "valuation": valuation,
        "normalized_valuation": _normalized("alice"),
        "snapshot_time": "2026-05-22T18:00:00",
    }

    class FakeReadService:
        def build_snapshot(self, **_kwargs):
            return snapshot

        def get_distribution(self, **_kwargs):
            raise RuntimeError("distribution failed")

    class FakePortfolio:
        def build_cash_flow_dataset(self, **_kwargs):
            return _CashFlowDatasetStub("payload-error-dataset")

        def record_nav(self, *_args, **_kwargs):
            return _nav_record()

    class FakeStorage:
        def get_nav_history(self, *_args, **_kwargs):
            return []

    result = DailyAccountNavService(
        account="alice",
        storage=FakeStorage(),
        portfolio=FakePortfolio(),
        read_service=FakeReadService(),
    ).run(
        nav_date="2026-05-22",
        dry_run=False,
        confirm=True,
        run_id="run-payload-error",
    )

    assert {key: value for key, value in result.items() if key != "nav_result"} == {
        "success": False,
        "status": "partial",
        "error": "distribution failed",
        "account": "alice",
        "date": "2026-05-22",
        "run_id": "run-payload-error",
        "dry_run": False,
        "confirm": True,
        "nav_persisted": True,
    }
    assert result["nav_result"]["success"] is True
    assert result["nav_result"]["nav"] == 1.2345


def test_post_preflight_snapshot_failure_keeps_sanitized_holdings_facts():
    class ValidatedSnapshot:
        warnings = ()

        @staticmethod
        def to_valuation_holdings():
            return []

        @staticmethod
        def provenance():
            return {"normalized_holdings_digest": "digest-1"}

    class PassingPreflight:
        def prepare_account(self, **_kwargs):
            return {
                "success": True,
                "status": "valid",
                "validated_snapshot": ValidatedSnapshot(),
                "case_keys": [],
                "blocking_case_keys": [],
                "workflow": {"closed_case_keys": ["case-closed"]},
                "action_items": [],
                "action_item_count": 0,
                "action_item_omitted_count": 0,
            }

    class BrokenReadService:
        def build_snapshot(self, **_kwargs):
            raise RuntimeError("valuation failed")

    result = AccountNavRecorderService(
        account="alice",
        storage=SimpleNamespace(),
        portfolio=SimpleNamespace(),
        read_service=BrokenReadService(),
        holdings_preflight=PassingPreflight(),
    ).record(
        nav_date="2026-05-22",
        dry_run=False,
        confirm=True,
        run_id="run-post-preflight-error",
    )

    assert result["success"] is False
    assert result["error"] == "valuation failed"
    assert result["holdings_preflight"]["workflow"]["closed_case_keys"] == [
        "case-closed"
    ]
    assert "validated_snapshot" not in result["holdings_preflight"]


def test_report_payload_failure_keeps_holdings_facts(monkeypatch):
    preflight = {
        "success": True,
        "status": "valid",
        "workflow": {"closed_case_keys": ["case-closed"]},
        "case_keys": [],
        "blocking_case_keys": [],
        "action_items": [],
        "action_item_count": 0,
        "action_item_omitted_count": 0,
    }

    def fake_record(_self, **_kwargs):
        return {
            "success": True,
            "account": "alice",
            "date": "2026-05-22",
            "run_id": "run-payload-holdings-error",
            "snapshot": {"valuation": SimpleNamespace()},
            "nav_record": _nav_record(),
            "nav_result": {"success": True},
            "holdings_preflight": preflight,
        }

    monkeypatch.setattr(AccountNavRecorderService, "record", fake_record)

    class BrokenReadService:
        def get_distribution(self, **_kwargs):
            raise RuntimeError("payload failed")

    class FakeStorage:
        def get_nav_history(self, *_args, **_kwargs):
            return []

    result = DailyAccountNavService(
        account="alice",
        storage=FakeStorage(),
        portfolio=SimpleNamespace(),
        read_service=BrokenReadService(),
    ).run(
        nav_date="2026-05-22",
        dry_run=False,
        confirm=True,
    )

    assert result["success"] is False
    assert result["error"] == "payload failed"
    assert result["holdings_preflight"] == preflight


def test_daily_nav_job_skips_non_business_day():
    result = DailyNavJobService(
        storage=SimpleNamespace(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
    ).run(nav_date="2026-05-23")

    assert result["success"] is True
    assert result["status"] == "skipped_non_business_day"
    assert result["calendar"]["reason"] == "weekend"
    assert result["items"] == []


def test_daily_nav_job_auto_date_uses_previous_business_day():
    calls = []

    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **kwargs):
            calls.append(kwargs)
            return {"success": True, "account": self.account}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(
            holidays=["2026-05-22"],
            market_days=lambda _day: {"CN": False, "HK": True, "US": True},
        ),
        account_runner_factory=FakeRunner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(
        run_date="2026-05-25",
        account="alice",
        dry_run=False,
        confirm=True,
        run_id="run-job-auto-date",
    )

    assert result["success"] is True
    assert result["date"] == "2026-05-22"
    assert result["calendar"] == {
        "business_day": True,
        "reason": "market_open",
        "date": "2026-05-22",
        "markets": {"CN": False, "HK": True, "US": True},
    }
    assert calls[0]["nav_date"] == date(2026, 5, 22)
    context = calls[0]["nav_write_context"]
    assert context.status == "final"
    assert context.writer == "daily-nav-job"
    assert context.nav_date == date(2026, 5, 22)
    assert context.run_id == "run-job-auto-date:alice"


def test_daily_nav_job_replay_requires_explicit_single_account_scope():
    service = DailyNavJobService(
        storage=SimpleNamespace(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
    )

    missing_account = service.run(
        nav_date="2026-05-22",
        accounts="alice,bob",
        valuation_ref="nav-valuation-evidence:v1:x:2026-05-22:" + "1" * 64,
    )
    missing_date = service.run(
        account="alice",
        valuation_ref="nav-valuation-evidence:v1:alice:2026-05-22:" + "1" * 64,
    )
    multiple_accounts = service.run(
        nav_date="2026-05-22",
        account="alice,bob",
        valuation_ref="nav-valuation-evidence:v1:alice:2026-05-22:" + "1" * 64,
    )

    assert missing_account["success"] is False
    assert missing_date["success"] is False
    assert multiple_accounts["success"] is False
    assert "one explicit account and nav_date" in missing_account["error"]


def test_daily_nav_job_passes_replay_ref_with_replay_finality():
    calls = []

    class EvidenceStore:
        @staticmethod
        def load(reference, **_kwargs):
            return {"valuation_ref": reference}

    class Storage:
        @staticmethod
        def audit_nav_history_duplicates(account=None):
            return {"success": True, "duplicate_group_count": 0}

        @staticmethod
        def get_nav_on_date(account, nav_date):
            return None

    class Runner:
        def __init__(self, account):
            self.account = account

        def run(self, **kwargs):
            calls.append(kwargs)
            return {"success": True, "account": self.account}

    reference = "nav-valuation-evidence:v1:alice:2026-05-22:" + "1" * 64
    result = DailyNavJobService(
        storage=Storage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=Runner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
        valuation_evidence_store=EvidenceStore(),
    ).run(
        nav_date="2026-05-22",
        account="alice",
        valuation_ref=reference,
    )

    assert result["success"] is True
    assert calls[0]["valuation_ref"] == reference
    assert calls[0]["nav_write_context"].write_reason == (
        "canonical_daily_nav_replay"
    )


def test_daily_nav_job_rejects_invalid_replay_before_any_preflight():
    class Storage:
        @staticmethod
        def audit_nav_history_duplicates(**_kwargs):
            raise AssertionError("duplicate audit must not run")

    class EvidenceStore:
        @staticmethod
        def load(*_args, **_kwargs):
            raise ValueError("invalid replay capability")

    class Preflight:
        @staticmethod
        def scan_global_orphans(**_kwargs):
            raise AssertionError("global preflight must not run")

    result = DailyNavJobService(
        storage=Storage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        holdings_preflight=Preflight(),
        valuation_evidence_store=EvidenceStore(),
    ).run(
        nav_date="2026-05-22",
        account="alice",
        valuation_ref="invalid",
    )

    assert result["success"] is False
    assert result["stage"] == "valuation_evidence_preflight"
    assert result["error"] == "invalid replay capability"


def test_daily_nav_job_skips_existing_nav_when_no_overwrite():
    calls = []

    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            calls.append(("get_nav_on_date", account, nav_date))
            return SimpleNamespace(
                record_id="rec_nav_1",
                nav=1.23,
                total_value=123.0,
                details={"finality": _finality()},
            )

        def reconcile_cash_flows(self, **_kwargs):
            raise AssertionError("daily precheck must not reconcile cash flows")

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=lambda _account: (_ for _ in ()).throw(AssertionError("runner should not run")),
    ).run(nav_date="2026-05-22", account="alice")

    assert result["success"] is True
    assert result["summary"] == {"skipped_existing_nav": 1}
    assert result["items"][0]["record_id"] == "rec_nav_1"
    assert result["items"][0]["finality"]["status"] == "final"
    assert calls == [
        ("get_nav_on_date", "alice", date(2026, 5, 22)),
    ]


def test_daily_nav_job_skips_validated_repair_finality():
    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return SimpleNamespace(
                record_id="rec_nav_repair",
                nav=1.23,
                total_value=123.0,
                details={"finality": _finality(writer="nav-repair")},
            )

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=lambda _account: (_ for _ in ()).throw(AssertionError("runner should not run")),
    ).run(nav_date="2026-05-22", account="alice")

    assert result["success"] is True
    assert result["items"][0]["status"] == "skipped_existing_nav"
    assert result["items"][0]["finality"]["writer"] == "nav-repair"


def test_daily_nav_job_blocks_legacy_existing_nav_without_finality():
    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return SimpleNamespace(record_id="legacy", nav=1.23, total_value=123.0, details={})

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=lambda _account: (_ for _ in ()).throw(AssertionError("runner should not run")),
    ).run(nav_date="2026-05-22", account="alice")

    assert result["success"] is False
    assert result["status"] == "failed"
    assert result["summary"] == {"existing_nav_not_final": 1}
    assert result["items"][0]["finality_reason"] == "missing_finality"
    assert "classify or repair" in result["items"][0]["error"]


def test_daily_nav_job_blocks_manual_or_mismatched_finality():
    details_by_account = {
        "manual": {"finality": _finality(status="manual", writer="nav-record")},
        "mismatch": {"finality": _finality(nav_date="2026-05-21")},
        "unknown-writer": {"finality": _finality(writer="typo")},
        "writer-mismatch": {"finality": _finality(writer="close-nav")},
        "bad-time": {"finality": {**_finality(), "valuation_as_of": "not-a-time"}},
        "missing-time": {"finality": {key: value for key, value in _finality().items() if key != "valuation_as_of"}},
    }

    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return SimpleNamespace(record_id=account, nav=1.23, total_value=123.0, details=details_by_account[account])

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=lambda _account: (_ for _ in ()).throw(AssertionError("runner should not run")),
    ).run(
        nav_date="2026-05-22",
        accounts=["manual", "mismatch", "unknown-writer", "writer-mismatch", "bad-time", "missing-time"],
    )

    assert result["success"] is False
    assert [item["finality_reason"] for item in result["items"]] == [
        "status_not_final",
        "nav_date_mismatch",
        "unsupported_writer",
        "writer_status_mismatch",
        "invalid_valuation_as_of",
        "missing_valuation_as_of",
    ]


def test_daily_nav_job_reports_existing_nav_snapshot_recovery_required():
    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return SimpleNamespace(
                record_id="rec_nav_1",
                nav=1.23,
                total_value=123.0,
                details={
                    "finality": _finality(),
                    "snapshot_status": "failed",
                    "snapshot_task_id": "repair_snapshot_1",
                    "snapshot_error": "snapshot write failed",
                },
            )

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=lambda _account: (_ for _ in ()).throw(AssertionError("runner should not run")),
    ).run(nav_date="2026-05-22", account="alice")

    assert result["success"] is False
    assert result["status"] == "recovery_required"
    assert result["items"][0] == {
        "status": "recovery_required",
        "success": False,
        "account": "alice",
        "date": "2026-05-22",
        "record_id": "rec_nav_1",
        "nav": 1.23,
        "total_value": 123.0,
        "snapshot_persisted": False,
        "snapshot_error": "snapshot write failed",
        "error": "snapshot write failed",
        "task_id": "repair_snapshot_1",
        "retry_command": "pm compensation retry --task-id repair_snapshot_1 --confirm",
    }


def test_daily_nav_job_reports_unresolved_local_snapshot_recovery_required():
    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return SimpleNamespace(
                record_id="rec_nav_1",
                nav=1.23,
                total_value=123.0,
                details={"finality": _finality()},
            )

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    compensation = SimpleNamespace(
        find_unresolved_by_related_record=lambda record_id: {
            "task_id": "repair_snapshot_2",
            "error": "details patch failed",
        }
        if record_id == "rec_nav_1"
        else None
    )
    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object(), compensation=compensation),
        calendar=BusinessCalendarService(),
        account_runner_factory=lambda _account: (_ for _ in ()).throw(AssertionError("runner should not run")),
    ).run(nav_date="2026-05-22", account="alice")

    assert result["success"] is False
    assert result["status"] == "recovery_required"
    assert result["items"][0]["status"] == "recovery_required"
    assert result["items"][0]["task_id"] == "repair_snapshot_2"
    assert result["items"][0]["error"] == "details patch failed"
    assert result["items"][0]["retry_command"] == "pm compensation retry --task-id repair_snapshot_2 --confirm"


def test_daily_nav_job_preserves_account_runner_partial_status():
    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **_kwargs):
            return {"success": False, "status": "partial", "account": self.account, "nav_persisted": True}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(nav_date="2026-05-22", account="alice")

    assert result["success"] is False
    assert result["status"] == "partial"
    assert result["summary"] == {"partial": 1}
    assert result["items"][0]["status"] == "partial"
    assert result["items"][0]["nav_persisted"] is True


def test_daily_nav_job_skips_when_discovery_finds_no_accounts():
    class FakeStorage:
        def get_raw_holdings(self, **_kwargs):
            return []

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=lambda _account: (_ for _ in ()).throw(AssertionError("runner should not run")),
    ).run(nav_date="2026-05-22")

    assert result["success"] is True
    assert result["status"] == "skipped_no_accounts"
    assert result["summary"] == {"skipped_no_accounts": 1}
    assert result["items"] == []


def test_daily_nav_job_discovers_invalid_raw_row_instead_of_skipping_account():
    class FakeStorage:
        def get_raw_holdings(self, **_kwargs):
            return [
                RawHoldingRecord(
                    record_id="rec-invalid",
                    raw_fields={"account": "alice", "quantity": "not-a-number"},
                )
            ]

        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

    class BlockingPreflight:
        def scan_global_orphans(self, **_kwargs):
            return {"success": True, "status": "valid", "scope": "global"}

    calls = []

    class FakeRunner:
        def __init__(self, account):
            calls.append(account)

        def run(self, **_kwargs):
            return {
                "success": False,
                "status": "holdings_confirmation_required",
                "account": calls[-1],
            }

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=BlockingPreflight(),
    ).run(nav_date="2026-05-22")

    assert calls == ["alice"]
    assert result["success"] is False
    assert result["status"] == "failed"
    assert result["summary"] == {"holdings_confirmation_required": 1}


def test_daily_nav_job_preserves_exact_global_holdings_preflight_at_task_scope():
    global_preflight = {
        "success": True,
        "status": "valid",
        "scope": "global",
        "case_keys": [],
        "pending_case_keys": [],
        "blocking_case_keys": [],
        "workflow": {"closed_case_keys": ["global-case-closed"]},
        "action_items": [],
        "action_item_count": 0,
        "action_item_omitted_count": 0,
    }

    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

    class GlobalPreflight:
        def scan_global_orphans(self, **_kwargs):
            return global_preflight

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **_kwargs):
            return {"success": True, "status": "written", "account": self.account}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=GlobalPreflight(),
    ).run(
        nav_date="2026-05-22",
        account="alice",
        dry_run=False,
        confirm=True,
    )

    assert result["success"] is True
    assert result["global_holdings_preflight"] is global_preflight
    assert "holdings_preflight" not in result["items"][0]


def test_daily_nav_job_raw_discovery_failure_never_becomes_no_accounts():
    class FakeStorage:
        def get_raw_holdings(self, **_kwargs):
            raise RuntimeError("holdings pagination incomplete")

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=lambda _account: (_ for _ in ()).throw(
            AssertionError("runner should not run")
        ),
    ).run(nav_date="2026-05-22")

    assert result["success"] is False
    assert result["status"] == "holdings_source_unavailable"
    assert "pagination incomplete" in result["error"]


def test_daily_nav_job_raw_discovery_ignores_valid_zero_but_keeps_missing_quantity():
    class FakeStorage:
        def get_raw_holdings(self, **_kwargs):
            return [
                RawHoldingRecord(
                    record_id="rec-zero",
                    raw_fields={"account": "zero", "quantity": 0},
                ),
                RawHoldingRecord(
                    record_id="rec-missing",
                    raw_fields={"account": "missing"},
                ),
            ]

        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

    calls = []

    class FakeRunner:
        def __init__(self, account):
            calls.append(account)

        def run(self, **_kwargs):
            return {"success": True, "status": "recorded", "account": calls[-1]}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(nav_date="2026-05-22")

    assert result["success"] is True
    assert calls == ["missing"]


def test_daily_nav_job_performs_no_separate_cash_flow_reconcile_scan():
    calls = []

    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

        def reconcile_cash_flows(self, **kwargs):
            raise AssertionError("daily job must not reconcile cash flows")

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **kwargs):
            calls.append(("runner", self.account, kwargs["dry_run"]))
            return {"success": True, "account": self.account}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(nav_date="2026-05-22", account="alice", dry_run=False, confirm=True)

    assert result["success"] is True
    assert calls == [("runner", "alice", False)]


def test_daily_nav_job_converts_account_dataset_failure_and_continues_accounts():
    class Storage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

        def reconcile_cash_flows(self, **_kwargs):
            raise AssertionError("daily job must not reconcile cash flows")

    class Runner:
        def __init__(self, account):
            self.account = account

        def run(self, **_kwargs):
            if self.account == "alice":
                raise RuntimeError("cash-flow dataset blocked")
            return {"success": True, "status": "dry_run", "account": self.account}

    result = DailyNavJobService(
        storage=Storage(),
        portfolio=SimpleNamespace(reporting_service=object(), compensation=None),
        calendar=BusinessCalendarService(),
        account_runner_factory=Runner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(
        nav_date="2026-05-21",
        accounts="alice,bob",
        dry_run=True,
        run_id="run-cash-flow-error",
    )

    assert result["success"] is False
    assert result["status"] == "partial"
    assert result["items"][0]["stage"] == "account_nav"
    assert result["items"][0]["failure"] == {
        "stage": "account_nav",
        "exception_type": "RuntimeError",
        "message": "cash-flow dataset blocked",
    }
    assert result["items"][1]["success"] is True


def test_daily_nav_job_runs_each_account_through_account_runner():
    calls = []

    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **kwargs):
            calls.append((self.account, kwargs))
            return {
                "success": True,
                "account": self.account,
                "nav_result": {"success": True, "nav": 1.23},
                "distribution": {"success": True},
            }

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(
        nav_date="2026-05-22",
        accounts=["alice", "bob"],
        price_timeout=9,
        dry_run=False,
        confirm=True,
        overwrite_existing=True,
        run_id="run-job-1",
    )

    assert result["success"] is True
    assert result["status"] == "completed"
    assert result["summary"] == {"written": 2}
    assert [account for account, _kwargs in calls] == ["alice", "bob"]
    assert calls[0][1]["nav_date"] == date(2026, 5, 22)
    assert calls[0][1]["price_timeout"] == 9
    assert calls[0][1]["dry_run"] is False
    assert calls[0][1]["overwrite_existing"] is True
    assert calls[0][1]["run_id"] == "run-job-1:alice"
    assert calls[0][1]["run_quote_pool"] is calls[1][1]["run_quote_pool"]
    assert result["pricing_summary"] == {
        "unique_requested": 0,
        "fetch_attempted": 0,
        "fetcher_resolved": 0,
        "run_reused": 0,
        "retried": 0,
        "failed_unique": 0,
    }


def test_daily_nav_job_shares_quotes_incrementally_across_accounts():
    fetch_calls = []

    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    def fetch_batch(codes, **_kwargs):
        fetch_calls.append(list(codes))
        return {
            code: {"price": 100, "currency": "USD", "cny_price": 700, "source": "test"}
            for code in codes
        }

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **kwargs):
            codes = ["FUTU", "PDD", "TCOM"] if self.account == "lx" else ["FUTU", "PDD", "TCOM", "SPY", "BABA"]
            prices = kwargs["run_quote_pool"].fetch_batch(
                codes,
                fetch_batch=fetch_batch,
                asset_type_map={code: AssetType.US_STOCK for code in codes},
            )
            assert set(prices) == set(codes)
            return {"success": True, "account": self.account}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(
        nav_date="2026-05-22",
        accounts=["lx", "sy"],
        dry_run=False,
        confirm=True,
    )

    assert result["success"] is True
    assert fetch_calls == [["FUTU", "PDD", "TCOM"], ["SPY", "BABA"]]
    assert result["pricing_summary"] == {
        "unique_requested": 5,
        "fetch_attempted": 5,
        "fetcher_resolved": 5,
        "run_reused": 3,
        "retried": 0,
        "failed_unique": 0,
    }


def test_daily_nav_job_keeps_unique_quote_failure_isolated_to_later_account():
    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    def fetch_batch(codes, **_kwargs):
        return {
            code: {"price": 100, "currency": "USD", "cny_price": 700}
            for code in codes
            if code != "SPY"
        }

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **kwargs):
            codes = ["FUTU"] if self.account == "lx" else ["FUTU", "SPY"]
            prices = kwargs["run_quote_pool"].fetch_batch(
                codes,
                fetch_batch=fetch_batch,
                asset_type_map={code: AssetType.US_STOCK for code in codes},
            )
            if "SPY" not in prices and self.account == "sy":
                return {"success": False, "status": "failed", "account": self.account, "error": "SPY missing"}
            return {"success": True, "account": self.account}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(nav_date="2026-05-22", accounts=["lx", "sy"])

    assert result["status"] == "partial"
    assert result["items"][0]["success"] is True
    assert result["items"][1]["error"] == "SPY missing"
    assert result["pricing_summary"]["run_reused"] == 1
    assert result["pricing_summary"]["failed_unique"] == 1


def test_daily_nav_job_defaults_futu_sync_write_mode_to_job_mode():
    calls = []

    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **kwargs):
            calls.append(kwargs)
            return {"success": True, "account": self.account}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(
        nav_date="2026-05-22",
        account="lx",
        dry_run=False,
        confirm=True,
        sync_futu_cash_mmf=True,
        run_id="run-job-1",
    )

    assert result["success"] is True
    assert calls[0]["sync_futu_cash_mmf"] is True
    assert calls[0]["sync_futu_dry_run"] is False


def test_daily_nav_job_never_writes_futu_sync_during_dry_run():
    calls = []

    class FakeStorage:
        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

        def reconcile_cash_flows(self, **_kwargs):
            return {"success": True, "change_count": 0, "error_count": 0}

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **kwargs):
            calls.append(kwargs)
            return {"success": True, "account": self.account}

    result = DailyNavJobService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=_PassingGlobalHoldingsPreflight(),
    ).run(
        nav_date="2026-05-22",
        account="lx",
        dry_run=True,
        sync_futu_cash_mmf=True,
        sync_futu_dry_run=False,
    )

    assert result["success"] is True
    assert calls[0]["sync_futu_dry_run"] is True


@pytest.fixture(autouse=True)
def _custom_deployment_nav_scope(nav_scope_config):
    nav_scope_config(['lx', 'sy', 'alice', 'bob', 'zero', 'missing', 'manual', 'mismatch', 'unknown-writer', 'writer-mismatch', 'bad-time', 'missing-time'])
