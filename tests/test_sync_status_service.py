"""Offline tests for SyncStatusService (sync gaps, freshness & group status)."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
from src.app.account_group_service import AccountGroupService
from src.app.cash_flow_effect_store import CashFlowEffectStore, compute_effect_source_hash
from src.app.compensation_service import CompensationService
from src.app.futu_balance_sync_service import (
    FutuBalanceSyncService,
    FutuPortfolioSnapshot,
)
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.nav_finality import NavWriteContext
from src.app.operation_state_store import OperationStateStore
from src.app.sync_status_service import SyncStatusService
from src.domain.cash_flow_contracts import (
    CompletedCashFlowFacts,
    ManualCashFlowFacts,
    RawCashFlowRecord,
)
from src.domain.group_aggregation import FORBIDDEN_COMPOSITE_KEYS
from src.models import AssetType, NAVHistory
from src.storage.sqlite import SqliteStorage


class _FixedCalendar:
    def __init__(self, expected: date):
        self._expected = expected

    def default_nav_date(self, run_date=None):
        return self._expected


def _final_details(nav_date: str) -> dict:
    return {
        "finality": NavWriteContext(
            status="final",
            writer="daily-nav-job",
            write_reason="canonical_daily_nav_job",
            nav_date=date.fromisoformat(nav_date),
            valuation_as_of=f"{nav_date}T16:00:00+08:00",
            run_id=f"run-{nav_date}",
        ).to_details()
    }


def test_sync_status_reports_per_account_gaps_freshness_blockers_and_groups(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    storage = SqliteStorage(
        db_path=data_dir / "portfolio.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )
    eff_store = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir / "cash_flow_effects.sqlite3",
    )
    op_store = OperationStateStore(
        db_path=data_dir / "pm_operation_state.sqlite3",
        data_dir=data_dir,
    )
    evidence = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    comp = CompensationService(storage=storage, queue_file=data_dir / "compensation_tasks.jsonl")

    now_utc = datetime(2026, 7, 27, 8, 0, 0, tzinfo=UTC)
    expected_nav = date(2026, 7, 24)

    ag_svc = AccountGroupService(
        storage=storage,
        evidence_store=evidence,
        futu_profiles={"acc_fresh": {"acc_id": 1}, "acc_blocked": {"acc_id": 2}},
    )
    ag_svc.create_account(account_id="acc_fresh", display_name="Fresh Futu")
    ag_svc.create_account(account_id="acc_stale", display_name="Stale Manual")
    ag_svc.create_account(account_id="acc_blocked", display_name="Blocked Hybrid")
    ag_svc.create_account(account_id="acc_archived", display_name="Archived")
    ag_svc.update_account("acc_archived", status="archived", confirm=True)

    # acc_fresh: up-to-date final NAV + recent Futu sync
    storage.accounts.update_account(
        "acc_fresh",
        online_sync_at_utc=(now_utc - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
    )
    storage.holdings.create_holding_decimal(
        account="acc_fresh",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
        data_source="futu_sync",
    )
    storage.write_nav_record(
        NAVHistory(
            date=expected_nav,
            account="acc_fresh",
            total_value=100.0,
            shares=100.0,
            nav=1.0,
            details=_final_details(expected_nav.isoformat()),
        )
    )

    # acc_stale: NAV behind by 4 days + stale manual snapshot (20 days old)
    storage.accounts.update_account(
        "acc_stale",
        manual_snapshot_at_utc=(now_utc - timedelta(days=20)).isoformat().replace("+00:00", "Z"),
    )
    storage.holdings.create_holding_decimal(
        account="acc_stale",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="200.00",
        currency="CNY",
        data_source="manual",
    )
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 7, 20),
            account="acc_stale",
            total_value=200.0,
            shares=200.0,
            nav=1.0,
            details=_final_details("2026-07-20"),
        )
    )

    # acc_blocked: failed Futu receipt + stuck applying effect + foreign cash flow missing FX confirmation
    evidence.save(
        "acc_blocked",
        "sync-fail-1",
        {"success": False, "sync_run_id": "sync-fail-1", "failure": {"reason_code": "OPEND_DOWN"}},
    )
    src = {
        "record_id": "cf_stuck",
        "account": "acc_blocked",
        "broker": "华泰",
        "currency": "CNY",
        "signed_amount": "50.00",
        "flow_date": "2026-07-24",
    }
    e_stuck = eff_store.create_version(
        source=src,
        source_hash=compute_effect_source_hash(src),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        e_stuck["effect_id"],
        state="applying",
        event_type="applying",
        expected_states={"pending"},
    )
    # Add USD cash flow without FX confirmation in op_store
    usd_manual = ManualCashFlowFacts.require(
        RawCashFlowRecord(
            record_id="cf_usd_unconfirmed",
            raw_fields={
                "flow_date": date(2026, 7, 24),
                "account": "acc_blocked",
                "broker": "IBKR",
                "amount": Decimal("100.00"),
                "currency": "USD",
            },
            source="test",
        )
    )
    usd_facts = CompletedCashFlowFacts.require(
        RawCashFlowRecord(
            record_id="cf_usd_unconfirmed",
            raw_fields={
                "flow_date": date(2026, 7, 24),
                "account": "acc_blocked",
                "broker": "IBKR",
                "amount": Decimal("100.00"),
                "currency": "USD",
                "flow_type": usd_manual.expected_flow_type,
                "exchange_rate": Decimal("7.2"),
                "cny_amount": Decimal("720.00"),
                "dedup_key": usd_manual.expected_dedup_key,
                "source": "manual",
            },
            source="test",
        )
    )
    storage.add_cash_flow(usd_facts)

    # Create two groups: one aligned fresh, one mixed fresh + stale
    ag_svc.create_group(name="Only Fresh", account_ids=["acc_fresh"])
    ag_svc.create_group(name="Fresh And Stale", account_ids=["acc_fresh", "acc_stale"])

    # Create one valid consistent-recovery manifest in backup dir
    backup_dir = data_dir / "backups" / "rec-20260727"
    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / "manifest.json").write_text(
        json.dumps({
            "mode": "consistent-recovery",
            "quiesce_mode": "maintenance",
            "created_at_utc": "2026-07-27T01:00:00Z",
            "write_seq": 5,
        }),
        encoding="utf-8",
    )

    sync_svc = SyncStatusService(
        storage=storage,
        effect_store=eff_store,
        operation_store=op_store,
        evidence_store=evidence,
        compensation=comp,
        calendar=_FixedCalendar(expected_nav),
        backup_root=data_dir / "backups",
        now_utc_factory=lambda: now_utc,
        futu_profiles={"acc_fresh": {"acc_id": 1}, "acc_blocked": {"acc_id": 2}},
    )

    seq_before = storage.get_write_seq()
    status = sync_svc.get_status()
    assert status["read_only"] is True
    assert status["composite_nav_supported"] is False
    assert FORBIDDEN_COMPOSITE_KEYS.isdisjoint(status.keys())
    assert status["storage_backend"] == "sqlite"
    assert status["schema_version"] == 1
    assert status["latest_consistent_recovery"]["status"] == "available"
    assert status["latest_consistent_recovery"]["write_seq"] == 5
    # Strictly read-only
    assert storage.get_write_seq() == seq_before

    by_acc = {a["account_id"]: a for a in status["accounts"]}
    assert by_acc["acc_fresh"]["valuation_freshness"] == "fresh"
    assert by_acc["acc_fresh"]["nav_up_to_date"] is True
    assert by_acc["acc_fresh"]["gaps"] == []

    assert by_acc["acc_stale"]["valuation_freshness"] == "stale"
    assert by_acc["acc_stale"]["nav_lag_days"] == 4
    stale_codes = {g["code"] for g in by_acc["acc_stale"]["gaps"]}
    assert {"NAV_BEHIND_BUSINESS_DAY", "MANUAL_SNAPSHOT_STALE"}.issubset(stale_codes)

    assert by_acc["acc_blocked"]["valuation_freshness"] == "blocked"
    blocked_codes = {g["code"] for g in by_acc["acc_blocked"]["gaps"]}
    assert {
        "FUTU_SYNC_FAILED",
        "EFFECT_APPLYING_IN_PROGRESS",
        "FX_CONFIRMATION_MISSING",
    }.issubset(blocked_codes)

    assert by_acc["acc_archived"]["valuation_freshness"] == "disabled"

    # Groups never fabricate composite NAV/returns and report date alignment honestly
    by_grp = {g["name"]: g for g in status["groups"]}
    assert by_grp["Only Fresh"]["status"] == "fresh"
    assert by_grp["Only Fresh"]["aligned_nav_date"] == "2026-07-24"
    assert by_grp["Only Fresh"]["composite_nav_supported"] is False
    assert FORBIDDEN_COMPOSITE_KEYS.isdisjoint(by_grp["Only Fresh"].keys())

    assert by_grp["Fresh And Stale"]["status"] == "stale"
    assert by_grp["Fresh And Stale"]["aligned_nav_date"] is None
    assert by_grp["Fresh And Stale"]["member_latest_nav_dates"] == {
        "acc_fresh": "2026-07-24",
        "acc_stale": "2026-07-20",
    }


def test_futu_sync_updates_sqlite_account_online_sync_at_utc_only_on_real_success(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    storage = SqliteStorage(
        db_path=data_dir / "portfolio.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="futu_opend")
    evidence = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")

    svc = FutuBalanceSyncService(storage, evidence_store=evidence)
    snap = FutuPortfolioSnapshot(
        source="futu-openapi",
        source_snapshot_id="snap-1",
        observed_at_utc="2026-07-27T01:23:45Z",
    )

    # Dry-run must NOT update online_sync_at_utc
    svc._persist_receipt_if_required(
        snap,
        {"success": True, "dry_run": True, "account": "lx", "sync_run_id": "run-dry"},
    )
    assert storage.accounts.get_account("lx")["online_sync_at_utc"] is None

    # Failed real sync must NOT update online_sync_at_utc
    svc._persist_receipt_if_required(
        snap,
        {"success": False, "dry_run": False, "account": "lx", "sync_run_id": "run-fail"},
    )
    assert storage.accounts.get_account("lx")["online_sync_at_utc"] is None

    # Successful real sync updates accounts.online_sync_at_utc
    svc._persist_receipt_if_required(
        snap,
        {"success": True, "dry_run": False, "account": "lx", "sync_run_id": "run-ok"},
    )
    assert storage.accounts.get_account("lx")["online_sync_at_utc"] == "2026-07-27T01:23:45Z"


def test_portfolio_service_pr4_facade_wiring(tmp_path):
    from src.service.application import PortfolioService

    data_dir = tmp_path / "facade_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    storage = SqliteStorage(
        db_path=data_dir / "portfolio.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )
    op_store = OperationStateStore(
        db_path=data_dir / "pm_operation_state.sqlite3",
        data_dir=data_dir,
    )
    service = PortfolioService(storage=storage, operation_state_store=op_store)

    ag = service.account_group_service(futu_profiles={})
    ag.create_account(account_id="acc1", display_name="Acc 1")
    mh = service.manual_holding_service()
    res = mh.create_holding(
        account_id="acc1",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="50.00",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )
    assert res["applied"] is True
    cf_api = service.cash_flow_api_service()
    assert cf_api.list_cash_flows(account="acc1")["count"] == 0
    sync_svc = service.sync_status_service(
        calendar=_FixedCalendar(date(2026, 7, 24)),
        backup_root=data_dir / "backups",
        futu_profiles={},
    )
    st = sync_svc.get_status()
    assert st["storage_backend"] == "sqlite"
    assert st["summary"]["account_count"] == 1


def test_finding_13_cross_account_applying_effect_disclosed_to_old_account_and_group(
    tmp_path,
):
    """Finding #13 [Medium]: Cross-account lx->sy applying effect blocks BOTH lx and lx-only group."""
    data_dir = tmp_path / "cross_acc_status"
    data_dir.mkdir(parents=True, exist_ok=True)
    storage = SqliteStorage(
        db_path=data_dir / "portfolio.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )
    eff_store = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir / "cash_flow_effects.sqlite3",
    )
    op_store = OperationStateStore(
        db_path=data_dir / "pm_operation_state.sqlite3",
        data_dir=data_dir,
    )
    evidence = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    ag = AccountGroupService(storage=storage, evidence_store=evidence, futu_profiles={})
    ag.create_account(account_id="lx", display_name="LX", sync_mode="manual")
    ag.create_account(account_id="sy", display_name="SY", sync_mode="manual")
    ag.create_group(name="LX Only Group", account_ids=["lx"])

    # Seed v1 applied on lx, then v2 applying on sy with frozen targets for BOTH lx and sy
    src_v1 = {
        "record_id": "cf_cross_1",
        "account": "lx",
        "broker": "华泰",
        "currency": "CNY",
        "signed_amount": "40.00",
        "flow_date": "2026-07-24",
    }
    eff_store.create_version(
        source=src_v1,
        source_hash=compute_effect_source_hash(src_v1),
        state="applied",
        mode="apply",
    )
    src_v2 = {
        "record_id": "cf_cross_1",
        "account": "sy",
        "broker": "华泰",
        "currency": "CNY",
        "signed_amount": "40.00",
        "flow_date": "2026-07-24",
    }
    e2 = eff_store.create_version(
        source=src_v2,
        source_hash=compute_effect_source_hash(src_v2),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        e2["effect_id"],
        state="applying",
        fields={
            "before_json": [
                {"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "quantity": "140.00"},
                {"account": "sy", "broker": "华泰", "asset_id": "CNY-CASH", "quantity": "0.00"},
            ],
            "targets_json": [
                {"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": 100.0},
                {"account": "sy", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": 40.0},
            ],
        },
        event_type="applying",
        expected_states={"pending"},
    )

    sync_svc = SyncStatusService(
        storage=storage,
        evidence_store=evidence,
        effect_store=eff_store,
        operation_store=op_store,
        calendar=_FixedCalendar(date(2026, 7, 24)),
        backup_root=data_dir / "backups",
        futu_profiles={},
    )

    # 1. Query ONLY old account lx -> MUST disclose applying blocker (count=1, deduplicated)
    lx_only = sync_svc.get_status(accounts=["lx"])
    assert len(lx_only["accounts"]) == 1
    lx_rep = lx_only["accounts"][0]
    assert lx_rep["account_id"] == "lx"
    assert lx_rep["applying_effect_count"] == 1
    assert lx_rep["unresolved_effect_count"] == 1
    assert lx_rep["valuation_freshness"] == "blocked"
    lx_codes = [g["code"] for g in lx_rep["gaps"]]
    assert lx_codes.count("EFFECT_APPLYING_IN_PROGRESS") == 1

    # 2. Group containing ONLY lx -> MUST show status='blocked' and member_gaps['lx']
    lx_grp = next(g for g in lx_only["groups"] if g["name"] == "LX Only Group")
    assert lx_grp["status"] == "blocked"
    assert lx_grp["blocker_count"] >= 1
    assert any(
        g["code"] == "EFFECT_APPLYING_IN_PROGRESS"
        for g in lx_grp["member_gaps"]["lx"]
    )

    # 3. Full status -> BOTH lx and sy show applying_effect_count=1 and blocked
    full = sync_svc.get_status()
    by_acc = {a["account_id"]: a for a in full["accounts"]}
    assert by_acc["lx"]["applying_effect_count"] == 1
    assert by_acc["lx"]["valuation_freshness"] == "blocked"
    assert by_acc["sy"]["applying_effect_count"] == 1
    assert by_acc["sy"]["valuation_freshness"] == "blocked"
