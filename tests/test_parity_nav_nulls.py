"""Shadow-only, independently proved daily and annual null metrics."""

import copy
import json
import shutil
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from src.app.cash_flow_effect_service import CashFlowEffectService
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.daily_nav_job_service import DailyNavJobService
from src.maintenance import sqlite_migration as migration
from src.storage.sqlite.backup import (
    backup_consistent_recovery,
    restore_consistent_recovery,
)
from tests.test_parity_option_close_cache import (
    seed_options,
    CountingCloses,
    evidence,
    _strict_offline_guard as _strict_offline_guard,
)
from tests.test_om_v1_dual_backend_parity import _FrozenPriceFetcher, _dedup

TARGET = "2026-02-18"
NOW = datetime(2026, 2, 19, 6, tzinfo=UTC)


def final_details(day):
    from src.app.nav_finality import NavWriteContext

    return json.dumps(
        {
            "finality": NavWriteContext(
                status="final",
                writer="daily-nav-job",
                write_reason="canonical_daily_nav_job",
                nav_date=date.fromisoformat(day),
                valuation_as_of=day + "T16:00:00+08:00",
            ).to_details()
        }
    )


def seed_gap(
    tmp_path,
    monkeypatch,
    *,
    annual=False,
    flows=False,
    only_two=True,
    previous="2026-02-16",
):
    data, _, storage, calendar = seed_options(tmp_path, monkeypatch)
    tables = storage.client.tables
    for account in ("lx", "sy"):
        template = next(
            row
            for row in tables["nav_history"]
            if row["fields"]["account"] == account
            and row["fields"]["date"] == "2026-01-15"
        )
        for day in ("2026-01-31", previous):
            extra = copy.deepcopy(template)
            extra["record_id"] = account + day.replace("-", "")
            extra["fields"].update(date=day, details=final_details(day))
            tables["nav_history"].append(extra)
        if flows:
            extra = copy.deepcopy(
                next(
                    r
                    for r in tables["cash_flow"]
                    if r["fields"]["account"] == account
                    and r["fields"]["currency"] == "CNY"
                )
            )
            extra["record_id"] = "gapcf_" + account
            f = extra["fields"]
            f.update(
                flow_date="2026-02-17",
                amount="100",
                cny_amount="100",
                dedup_key=_dedup("2026-02-17", account, f["broker"], "100", "CNY"),
            )
            tables["cash_flow"].append(extra)
    if annual:
        tables["nav_history"] = [
            r
            for r in tables["nav_history"]
            if not (
                r["fields"]["account"] == "sy"
                and r["fields"]["date"].startswith("2025")
            )
        ]
    if only_two:
        for table, rows in tables.items():
            tables[table] = [r for r in rows if r["fields"].get("account") != "hb"]
    from src.feishu_storage import FeishuStorage

    storage = FeishuStorage(client=storage.client)
    if only_two:
        # A NEW two-account book needs NEW matching workflow stores. Do not crop
        # an existing three-account recovery set or weaken its reference checks.
        from src.app.operation_state_store import OperationStateStore
        from src.domain.cash_flow_contracts import (
            RawCashFlowRecord,
            CompletedCashFlowFacts,
            cash_flow_generated_fingerprint,
        )

        original_data = data
        data = tmp_path / "gap-data"
        data.mkdir()
        CashFlowEffectStore.initialize(
            cutover_date="2026-01-01",
            db_path=data / "cash_flow_effects.sqlite3",
            data_dir=data,
        )
        operation = OperationStateStore(
            data / "pm_operation_state.sqlite3", data_dir=data
        )
        raw = next(row for row in tables["cash_flow"] if row["record_id"] == "cf_lx_02")
        complete = CompletedCashFlowFacts.require(
            RawCashFlowRecord(
                record_id=raw["record_id"], raw_fields=raw["fields"], source="feishu"
            )
        )
        operation.record_fx_confirmation(
            confirmation_id="gap-fx",
            record_id=raw["record_id"],
            source_hash=cash_flow_generated_fingerprint(complete),
            exchange_rate="7.2",
            exchange_rate_date="2026-01-12",
            exchange_rate_source="boc",
            exchange_rate_evidence_type="provider",
            cny_amount="3600",
            confirmation={},
        )
        shutil.copytree(
            original_data / "futu_sync_receipts", data / "futu_sync_receipts"
        )
    effects = CashFlowEffectStore(data / "cash_flow_effects.sqlite3", data_dir=data)
    CashFlowEffectService(storage=storage, store=effects, calendar=calendar).scan(
        enqueue_receipts=False
    )
    for effect in effects.list_effects(latest_only=True):
        if effect["effect_kind"] == "cash_flow" and effect["state"] != "applied":
            effects.update_effect(
                effect["effect_id"], state="applied", event_type="offline_seed"
            )
    path = tmp_path / "gap.sqlite3"
    migration.import_feishu_to_sqlite(
        target_path=path,
        feishu_storage=storage,
        data_dir=data,
        effects_db_path=data / "cash_flow_effects.sqlite3",
        dry_run=False,
        confirm=True,
    )
    counter = CountingCloses(limit=10000)
    monkeypatch.setattr(evidence, "_fetch_opend_daily_closes", counter)
    return data, path, storage, calendar, counter


def parity(data, path, storage, calendar, *, target=TARGET, now=NOW, **kwargs):
    return migration.run_parity_check(
        sqlite_path=path,
        feishu_storage=storage,
        as_of_month="2026-02",
        data_dir=data,
        effects_db_path=data / "cash_flow_effects.sqlite3",
        operation_db_path=data / "pm_operation_state.sqlite3",
        price_fetcher=_FrozenPriceFetcher(),
        calendar=calendar,
        now_utc=now,
        existing_nav_date="2026-01-15",
        calculable_nav_date=target,
        **kwargs,
    )


@pytest.mark.parametrize(
    "annual,flows", [(False, False), (False, True), (True, False), (True, True)]
)
def test_proved_nulls_two_rounds_and_empty_restore(
    tmp_path, monkeypatch, annual, flows
):
    data, path, storage, calendar, counter = seed_gap(
        tmp_path, monkeypatch, annual=annual, flows=flows
    )
    original_tables = copy.deepcopy(storage.client.tables)
    first = None
    for round_number in (1, 2, 3):
        if round_number == 3:
            bundle = tmp_path / "bundle"
            backup_consistent_recovery(
                out_dir=bundle,
                data_dir=data,
                db_path=path,
                effects_db_path=data / "cash_flow_effects.sqlite3",
                operation_db_path=data / "pm_operation_state.sqlite3",
            )
            data = tmp_path / "empty-restored"
            assert not data.exists()
            restore_consistent_recovery(
                from_dir=bundle, target_data_dir=data, verify_only=False, confirm=True
            )
            path = data / "portfolio.sqlite3"
        result = parity(data, path, storage, calendar)
        assert result["ok"], json.dumps(result["l2"]["nav_diffs"], default=str)
        l2 = result["l2"]
        assert l2["verified_case_count"] == 25
        plans = l2["nav_scenarios"]
        assert plans["feishu"] == plans["sqlite"]
        assert [
            r["status"] for r in plans["sqlite"]["scenario_a_existing_final"]["items"]
        ] == ["skipped_existing_nav"] * 2
        rows = plans["sqlite"]["scenario_b_calculable_day"]["items"]
        assert [r["status"] for r in rows] == ["dry_run"] * 2
        for row in rows:
            assert row["pnl"] is None
            if annual and row["account"] == "sy":
                assert row["ytd_pnl"] is None
            else:
                assert Decimal(row["ytd_pnl"]).is_finite()
            assert row["snapshot_plan_digest"].strip()
            base_nav = Decimal("1.006061") if row["account"] == "lx" else Decimal("1")
            expected_change = (
                (Decimal("100") / base_nav).quantize(Decimal(".01"))
                if flows
                else Decimal("0")
            )
            assert Decimal(row["share_change"]) == expected_change
        annotations = l2["nav_null_exceptions"]
        assert {(r["account"], r["field"]) for r in annotations} == {
            ("lx", "pnl"),
            ("sy", "pnl"),
        } | ({("sy", "ytd_pnl")} if annual else set())
        current = (rows, annotations)
        first = first or current
        assert current == first
        assert sum(counter.requests.values()) == 26 * round_number
        assert storage.client.tables == original_tables
        assert result["coverage"]["complete_cutover_parity"] is False


def test_annual_only_and_actual_shadow_binding_is_not_cutover(tmp_path, monkeypatch):
    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, annual=True, only_two=True, previous="2026-02-17"
    )
    output = tmp_path / "shadow.sqlite3"
    result = parity(
        data, path, storage, calendar, out_sqlite_shadow_effects_path=output
    )
    assert result["ok"]
    assert [
        (x["account"], x["field"]) for x in result["l2"]["nav_null_exceptions"]
    ] == [("sy", "ytd_pnl")]
    assert result["mode"] == "business_parity"
    assert result["coverage"]["complete_cutover_parity"] is False
    with pytest.raises(
        migration.MigrationError, match="SCOPED_SHADOW_NOT_CUTOVER_READY"
    ):
        migration._verify_shadow_binding(
            output,
            shadow_chains=migration._read_effects_snapshot(output),
            live_effects_database_id="unused",
        )


def reimport(tmp_path, data, storage):
    from src.feishu_storage import FeishuStorage

    storage = FeishuStorage(client=storage.client)
    path = tmp_path / "edited.sqlite3"
    migration.import_feishu_to_sqlite(
        target_path=path,
        feishu_storage=storage,
        data_dir=data,
        effects_db_path=data / "cash_flow_effects.sqlite3",
        dry_run=False,
        confirm=True,
    )
    return path, storage


def mutate_trial(monkeypatch, change):
    original = DailyNavJobService.run

    def run(self, **kwargs):
        result = original(self, **kwargs)
        if str(kwargs.get("nav_date")) == TARGET:
            change(self, result)
        return result

    monkeypatch.setattr(DailyNavJobService, "run", run)


@pytest.mark.parametrize("field", ["pnl", "ytd_pnl"])
@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "invalid",
        "single_null",
        "fabricated",
        "duplicate",
        "report",
        "wrong_date",
        "failure",
        "skip",
        "coverage",
    ],
)
def test_nulls_require_explicit_agreeing_successful_trial(
    tmp_path, monkeypatch, field, damage
):
    data, path, storage, calendar, _ = seed_gap(tmp_path, monkeypatch, annual=True)

    def change(job, result):
        row = next(r for r in result["items"] if r["account"] == "sy")
        nav = row["nav_result"]
        if damage == "missing":
            nav.pop(field, None)
        elif damage == "invalid":
            nav[field] = "NaN"
        elif damage == "single_null":
            if job.storage.backend_name == "sqlite":
                nav[field] = 0
                row["report"][field] = 0
                latest = row.get("nav_snapshot", {}).get("latest", {})
                if latest.get("date") == row["date"] and field in latest:
                    latest[field] = 0
        elif damage == "fabricated":
            nav[field] = 0
            row["report"][field] = 0
            latest = row.get("nav_snapshot", {}).get("latest", {})
            if latest.get("date") == row["date"] and field in latest:
                latest[field] = 0
        elif damage == "duplicate":
            row["nav_record"] = {field: "bad"}
        elif damage == "report":
            row["report"][field] = 0
        elif damage == "wrong_date":
            nav["date"] = "2026-02-17"
        elif damage == "failure":
            row["success"] = False
        elif damage == "skip":
            row["status"] = "skipped_existing_nav"
        elif damage == "coverage":
            result["items"].append(copy.deepcopy(row))

    mutate_trial(monkeypatch, change)
    result = parity(data, path, storage, calendar)
    assert not result["ok"]
    assert result["l2"]["nav_diffs"]
    assert result["l2"]["nav_null_refusals"]


@pytest.mark.parametrize(
    "damage",
    [
        "truncated_both",
        "different",
        "different_exact_value",
        "duplicate",
        "invalid_latest",
        "absent",
        "audit_unavailable",
    ],
)
def test_actual_full_history_not_shared_truncation_or_invalid_fallback(
    tmp_path, monkeypatch, damage
):
    from src.app.nav_record_service import NavRecordService
    from src.portfolio import PortfolioManager

    data, path, storage, calendar, _ = seed_gap(tmp_path, monkeypatch, annual=False)
    original = NavRecordService._load_navs

    def load(self, account):
        rows = original(self, account)
        if damage == "truncated_both":
            return [r for r in rows if r.date.year == 2026]
        if damage == "absent":
            return []
        rows = [r.model_copy(deep=True) for r in rows]
        latest = max(rows, key=lambda r: r.date)
        if damage == "duplicate":
            rows.append(latest.model_copy(deep=True))
        elif damage == "invalid_latest":
            latest.details = {"finality": {"status": "manual"}}
        elif self.storage.backend_name == "sqlite":
            if damage == "different":
                rows.remove(latest)
            elif damage == "different_exact_value":
                rows[rows.index(latest)] = latest.model_copy(
                    update={
                        "total_value": latest.exact_decimal("total_value")
                        + Decimal(".01")
                    }
                )
        return rows

    monkeypatch.setattr(NavRecordService, "_load_navs", load)
    if damage == "audit_unavailable":
        original_audit = PortfolioManager.__init__

        def init(self, *args, **kwargs):
            original_audit(self, *args, **kwargs)
            self.storage.audit_nav_history_duplicates = lambda account=None: {
                "success": True,
                "account": account,
                "duplicate_group_count": 0,
            }

        monkeypatch.setattr(PortfolioManager, "__init__", init)
    result = parity(data, path, storage, calendar)
    assert not result["ok"]
    assert result["l2"]["nav_null_refusals"]


@pytest.mark.parametrize(
    "previous,target,closed,reason",
    [
        ("2026-02-20", "2026-02-23", False, "normal_market_closure"),
        ("2026-02-16", "2026-02-18", True, "normal_market_closure"),
        ("2026-02-13", "2026-02-18", False, "history_gap"),
    ],
)
def test_calendar_classifies_missing_business_days_and_closures(
    tmp_path, monkeypatch, previous, target, closed, reason
):
    from src.app.business_calendar_service import BusinessCalendarService

    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, previous=previous
    )
    if closed:
        calendar = BusinessCalendarService(
            holidays=(),
            market_days=lambda day: dict.fromkeys(
                ("CN", "HK", "US"), day != date(2026, 2, 17) and day.weekday() < 5
            ),
        )
    now = datetime.combine(
        date.fromisoformat(target), datetime.min.time(), tzinfo=UTC
    ) + timedelta(days=1, hours=6)
    result = parity(data, path, storage, calendar, target=target, now=now)
    assert result["ok"], result["l2"]["nav_diffs"]
    annotations = result["l2"]["nav_null_exceptions"]
    assert {r["reason"] for r in annotations} == {reason}
    if previous == "2026-02-13":
        assert annotations[0]["closed_dates"] == ["2026-02-14", "2026-02-15"]
        assert annotations[0]["missing_business_dates"] == ["2026-02-16", "2026-02-17"]


def test_calendar_unknown_never_guessed(tmp_path, monkeypatch):
    from src.app.business_calendar_service import BusinessCalendarService

    data, path, storage, calendar, _ = seed_gap(tmp_path, monkeypatch)
    calendar = BusinessCalendarService(
        holidays=(),
        market_days=lambda day: dict.fromkeys(
            ("CN", "HK", "US"), None if day == date(2026, 2, 17) else day.weekday() < 5
        ),
    )
    result = parity(data, path, storage, calendar)
    assert not result["ok"]
    assert result["l2"]["nav_null_refusals"]


def test_january_annual_exception_does_not_waive_missing_month_pnl(
    tmp_path, monkeypatch
):
    data, path, storage, calendar, _ = seed_gap(tmp_path, monkeypatch, annual=True)
    result = parity(
        data,
        path,
        storage,
        calendar,
        target="2026-01-16",
        now=datetime(2026, 1, 17, 6, tzinfo=UTC),
    )
    assert not result["ok"]
    sy = next(
        r
        for r in result["l2"]["nav_scenarios"]["sqlite"]["scenario_b_calculable_day"][
            "items"
        ]
        if r["account"] == "sy"
    )
    assert sy["mtd_pnl"] is None and sy["ytd_pnl"] is None
    assert any(
        r["field"] == "ytd_pnl" and r["account"] == "sy"
        for r in result["l2"]["nav_null_exceptions"]
    )


@pytest.mark.parametrize(
    "field",
    [
        "total_value",
        "nav",
        "shares",
        "share_change",
        "mtd_nav_change",
        "ytd_nav_change",
        "mtd_pnl",
        "snapshot_plan_digest",
    ],
)
def test_no_other_required_metric_is_waived(tmp_path, monkeypatch, field):
    data, path, storage, calendar, _ = seed_gap(tmp_path, monkeypatch, annual=True)

    def change(job, result):
        row = result["items"][1]
        row["nav_result"][field] = ""
        if field != "snapshot_plan_digest":
            row["nav_record"] = {field: ""}

    mutate_trial(monkeypatch, change)
    assert not parity(data, path, storage, calendar)["ok"]


@pytest.mark.parametrize("last_year", ["2025-11-28", "2024-12-30"])
def test_annual_baseline_any_last_year_date_and_older_history(
    tmp_path, monkeypatch, last_year
):
    data, path, storage, calendar, _ = seed_gap(tmp_path, monkeypatch, annual=True)
    template = next(
        r
        for r in storage.client.tables["nav_history"]
        if r["fields"]["account"] == "sy"
    )
    row = copy.deepcopy(template)
    row["record_id"] = "sy_old_baseline"
    row["fields"].update(date=last_year, details=final_details(last_year))
    storage.client.tables["nav_history"].append(row)
    path, storage = reimport(tmp_path, data, storage)
    result = parity(data, path, storage, calendar)
    assert result["ok"], result["l2"]["nav_diffs"]
    annual = [r for r in result["l2"]["nav_null_exceptions"] if r["field"] == "ytd_pnl"]
    assert bool(annual) is last_year.startswith("2024")


def test_same_year_record_does_not_replace_real_annual_baseline(tmp_path, monkeypatch):
    data, path, storage, calendar, _ = seed_gap(tmp_path, monkeypatch, annual=False)

    def change(job, result):
        result["items"][1]["nav_result"]["ytd_pnl"] = None
        result["items"][1]["report"]["ytd_pnl"] = None

    mutate_trial(monkeypatch, change)
    assert not parity(data, path, storage, calendar)["ok"]


def test_no_post_trial_history_read_and_future_snapshot_not_mistaken(
    tmp_path, monkeypatch
):
    data, path, storage, calendar, _ = seed_gap(tmp_path, monkeypatch, annual=True)
    for account in ("lx", "sy"):
        template = next(
            r
            for r in storage.client.tables["nav_history"]
            if r["fields"]["account"] == account
        )
        row = copy.deepcopy(template)
        row["record_id"] = account + "future"
        row["fields"].update(date="2026-03-02", details=final_details("2026-03-02"))
        storage.client.tables["nav_history"].append(row)
    path, storage = reimport(tmp_path, data, storage)

    def change(job, result):
        job.storage.get_nav_history = lambda *a, **k: pytest.fail(
            "must use the actual trial snapshot, not a later history read"
        )

    mutate_trial(monkeypatch, change)
    result = parity(data, path, storage, calendar)
    assert result["ok"], result["l2"]["nav_diffs"]


def binding(path):
    import sqlite3

    with sqlite3.connect(path) as conn:
        return json.loads(
            dict(conn.execute("SELECT key,value FROM effect_meta"))[
                "shadow_binding_json"
            ]
        )


@pytest.mark.parametrize(
    "annual,previous",
    [(False, "2026-02-16"), (True, "2026-02-17"), (True, "2026-02-16")],
)
def test_each_exception_protects_actual_full_two_account_binding(
    tmp_path, monkeypatch, annual, previous
):
    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, annual=annual, only_two=True, previous=previous
    )
    output = tmp_path / "shadow-bound.sqlite3"
    result = parity(
        data, path, storage, calendar, out_sqlite_shadow_effects_path=output
    )
    assert migration._sqlite_account_ids(path) == ["lx", "sy"]
    assert result["ok"] and result["mode"] == "business_parity"
    assert not result["coverage"]["complete_cutover_parity"]
    proof = binding(output)
    assert (
        proof["complete_account_scope"] is False
        and proof["l2_verification_pending"] is False
    )
    assert proof["nav_null_exceptions"] == result["l2"]["nav_null_exceptions"]
    with pytest.raises(
        migration.MigrationError, match="SCOPED_SHADOW_NOT_CUTOVER_READY"
    ):
        migration._verify_shadow_binding(
            output,
            shadow_chains=migration._read_effects_snapshot(output),
            live_effects_database_id="unused",
        )


def test_continuous_complete_metrics_keep_original_cutover_coverage(
    tmp_path, monkeypatch
):
    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, only_two=True, previous="2026-02-17"
    )
    output = tmp_path / "strict.sqlite3"
    result = parity(
        data, path, storage, calendar, out_sqlite_shadow_effects_path=output
    )
    assert result["ok"] and result["mode"] == "full_parity"
    assert result["l2"]["nav_null_exceptions"] == []
    assert result["coverage"]["complete_cutover_parity"] is True
    proof = binding(output)
    assert (
        proof["complete_account_scope"] is True
        and proof["l2_verification_pending"] is False
    )


def test_mixed_accounts_do_not_share_a_daily_null_permission(tmp_path, monkeypatch):
    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, previous="2026-02-17"
    )
    for row in storage.client.tables["nav_history"]:
        if row["fields"]["account"] == "sy" and row["fields"]["date"] == "2026-02-17":
            row["fields"].update(date="2026-02-16", details=final_details("2026-02-16"))
    path, storage = reimport(tmp_path, data, storage)
    result = parity(data, path, storage, calendar)
    assert result["ok"]
    assert [
        (r["account"], r["field"]) for r in result["l2"]["nav_null_exceptions"]
    ] == [("sy", "pnl")]
    rows = result["l2"]["nav_scenarios"]["sqlite"]["scenario_b_calculable_day"]["items"]
    assert Decimal(rows[0]["pnl"]).is_finite() and rows[1]["pnl"] is None


@pytest.mark.parametrize("damage", ["nonfinal", "missing_total", "read_failure"])
def test_existing_invalid_annual_reference_is_not_absence(
    tmp_path, monkeypatch, damage
):
    from src.app.nav_record_service import NavRecordService

    data, path, storage, calendar, _ = seed_gap(tmp_path, monkeypatch)
    original = NavRecordService._load_navs

    def load(self, account):
        if damage == "read_failure":
            raise RuntimeError("offline history read failed")
        rows = original(self, account)
        result = []
        for row in rows:
            if row.date.year == 2025:
                row = row.model_copy(deep=True)
                if damage == "nonfinal":
                    row.details = {"finality": {"status": "manual"}}
                else:
                    row = row.model_copy(update={"total_value": None})
            result.append(row)
        return result

    monkeypatch.setattr(NavRecordService, "_load_navs", load)

    def change(job, result):
        for row in result["items"]:
            if row.get("nav_result"):
                row["nav_result"]["ytd_pnl"] = None
                if row.get("report"):
                    row["report"]["ytd_pnl"] = None

    mutate_trial(monkeypatch, change)
    result = parity(data, path, storage, calendar)
    assert not result["ok"]
    assert not any(r["field"] == "ytd_pnl" for r in result["l2"]["nav_null_exceptions"])


def test_non_null_continuous_trial_keeps_existing_strict_rules(tmp_path, monkeypatch):
    from src.app.nav_record_service import NavRecordService

    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, previous="2026-02-17"
    )
    original = NavRecordService._load_navs

    def load(self, account):
        return [
            row.model_copy(update={"details": {"finality": {"status": "manual"}}})
            if row.date == date(2026, 2, 17)
            else row
            for row in original(self, account)
        ]

    monkeypatch.setattr(NavRecordService, "_load_navs", load)
    result = parity(data, path, storage, calendar)
    assert result["ok"]
    assert result["l2"]["nav_null_exceptions"] == []


@pytest.mark.parametrize(
    "annual,previous",
    [(False, "2026-02-16"), (True, "2026-02-17"), (True, "2026-02-16")],
    ids=["daily", "annual", "daily_and_annual"],
)
@pytest.mark.parametrize("replacement", [0, 13.25])
@pytest.mark.parametrize("side", ["both", "sqlite"])
def test_model_layer_cannot_replace_formal_nulls_with_numbers(
    tmp_path, monkeypatch, annual, previous, replacement, side
):
    from src.portfolio import PortfolioManager

    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, annual=annual, previous=previous, flows=True
    )
    changed = []
    original = PortfolioManager.record_nav

    def record(self, account, *args, **kwargs):
        model = original(self, account, *args, **kwargs)
        if model.date == date.fromisoformat(TARGET) and (
            side == "both" or self.storage.backend_name == side
        ):
            for field in ("pnl", "ytd_pnl"):
                if getattr(model, field) is None:
                    changed.append((self.storage.backend_name, account, field))
                    setattr(model, field, replacement)
        return model

    monkeypatch.setattr(PortfolioManager, "record_nav", record)
    output = tmp_path / "model-layer-shadow.sqlite3"
    result = parity(
        data, path, storage, calendar, out_sqlite_shadow_effects_path=output
    )
    assert changed  # Inject before nav_result/report construction, on the actual model.
    assert not result["ok"], result["coverage"]
    assert result["l2"]["nav_null_refusals"] and result["l2"]["nav_diffs"]
    assert result["mode"] == "business_parity"
    assert not result["coverage"]["complete_cutover_parity"]
    proof = binding(output)
    assert proof["complete_account_scope"] is False
    assert proof["l2_verification_pending"] is False
    with pytest.raises(
        migration.MigrationError, match="SCOPED_SHADOW_NOT_CUTOVER_READY"
    ):
        migration._verify_shadow_binding(
            output,
            shadow_chains=migration._read_effects_snapshot(output),
            live_effects_database_id=CashFlowEffectStore(
                data / "cash_flow_effects.sqlite3", data_dir=data
            ).integrity_check()["database_id"],
            live_portfolio_digests=migration._compute_portfolio_effects_input_digests(path),
        )


@pytest.mark.parametrize("missing", ["exact_decimals", "pnl", "ytd_pnl"])
def test_numeric_fast_path_requires_explicit_formal_exact_keys(
    tmp_path, monkeypatch, missing
):
    from src.portfolio import PortfolioManager

    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, previous="2026-02-17"
    )
    original = PortfolioManager._calc_nav_metrics

    def calc(self, **kwargs):
        result = original(self, **kwargs)
        if str(kwargs["today"]) == TARGET:
            if missing == "exact_decimals":
                result.pop(missing)
            else:
                result["exact_decimals"].pop(missing)
        return result

    monkeypatch.setattr(PortfolioManager, "_calc_nav_metrics", calc)
    result = parity(data, path, storage, calendar)
    assert not result["ok"]
    assert result["l2"]["nav_null_refusals"] and result["l2"]["nav_diffs"]


@pytest.mark.parametrize("field", ["daily_appreciation", "year_appreciation"])
def test_numeric_fast_path_requires_agreeing_formal_null_states(
    tmp_path, monkeypatch, field
):
    from src.portfolio import PortfolioManager

    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, previous="2026-02-17"
    )
    original = PortfolioManager._calc_nav_metrics

    def calc(self, **kwargs):
        result = original(self, **kwargs)
        if str(kwargs["today"]) == TARGET:
            result[field] = None  # Exact output/model/result remain numeric.
        return result

    monkeypatch.setattr(PortfolioManager, "_calc_nav_metrics", calc)
    result = parity(data, path, storage, calendar)
    assert not result["ok"]
    assert result["l2"]["nav_null_refusals"] and result["l2"]["nav_diffs"]


@pytest.mark.parametrize("damage", ["missing", "duplicate", "account", "date"])
def test_numeric_fast_path_requires_one_matching_actual_calculation(
    tmp_path, monkeypatch, damage
):
    from src.maintenance.parity_nav_nulls import ParityNavTrial

    data, path, storage, calendar, _ = seed_gap(
        tmp_path, monkeypatch, previous="2026-02-17"
    )
    original = ParityNavTrial.__exit__

    def corrupt_evidence(self, *args):
        original(self, *args)
        for records in self.records.values():
            calculations = records[0]["calculations"]
            if damage == "missing":
                calculations.clear()
            elif damage == "duplicate":
                calculations.append(copy.deepcopy(calculations[0]))
            elif damage == "account":
                calculations[0][0]["account"] = "wrong-account"
            else:
                calculations[0][0]["today"] = date(2026, 2, 17)

    monkeypatch.setattr(ParityNavTrial, "__exit__", corrupt_evidence)
    result = parity(data, path, storage, calendar)
    assert not result["ok"]
    assert result["l2"]["nav_null_refusals"] and result["l2"]["nav_diffs"]
