"""Atomic NAV + holdings_snapshot single-transaction tests for SqliteStorage."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

from src import config
from src.app.cash_flow_summary_service import CashFlowSummaryService
from src.app.compensation_service import CompensationService
from src.app.nav_finality import NavWriteContext
from src.app.nav_record_service import NavRecordService
from src.app.snapshot_service import SnapshotService
from src.app.valuation_service import ValuationService
from src.domain.cash_flow_contracts import CashFlowDatasetSnapshot
from src.domain.nav_calculator import ClosedNavTarget, NavCalculator
from src.domain.snapshot_contracts import (
    NormalizedValuationSnapshot,
    SnapshotSetConflictError,
    SnapshotWriteAuthority,
    snapshot_dedup_key,
)
from src.local_cache import LocalPriceCache
from src.models import AssetClass, AssetType, Holding, NAVHistory, PortfolioValuation
from src.portfolio import PortfolioManager
from src.snapshot_models import HoldingSnapshot
from src.storage.sqlite import SqliteStorage


def _make_storage(tmp_path: Path) -> SqliteStorage:
    return SqliteStorage(
        db_path=tmp_path / "portfolio.sqlite3",
        data_dir=tmp_path,
        local_price_cache=LocalPriceCache(cache_file=tmp_path / "prices.json"),
        auto_initialize=True,
    )


def _make_valuation(
    *,
    account: str = "lx",
    holdings: list[Holding] | None = None,
    price_evidence: dict | None = None,
) -> tuple[PortfolioValuation, NormalizedValuationSnapshot]:
    items = holdings or [
        Holding(
            record_id="hld_1",
            asset_id="AAPL",
            asset_name="Apple",
            asset_type=AssetType.US_STOCK,
            account=account,
            broker="IBKR",
            quantity=10.0,
            avg_cost=150.0,
            currency="USD",
            asset_class=AssetClass.US_ASSET,
        ),
        Holding(
            record_id="hld_2",
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account=account,
            broker="IBKR",
            quantity=6000.0,
            currency="CNY",
            asset_class=AssetClass.CASH,
        ),
    ]
    evidence = price_evidence or {
        "AAPL": {
            "price": "200",
            "cny_price": "1400",
            "currency": "USD",
            "source": "test_provider",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
        "CNY-CASH": {
            "price": "1",
            "cny_price": "1",
            "currency": "CNY",
            "source": "fixed",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
    }
    normalized = ValuationService(
        manager=None,
        storage=Mock(),
        price_fetcher=None,
    ).calculate_normalized_valuation(
        account=account,
        holdings=items,
        price_snapshot=evidence,
        total_shares=0.0,
        holdings_provenance={
            "source_mode": "sqlite",
            "record_count": len(items),
            "normalized_holdings_digest": "a" * 64,
            "raw_record_digest": "b" * 64,
        },
    )
    return normalized.to_portfolio_valuation(), normalized


def _make_dataset(storage: SqliteStorage, account: str, nav_date: date, run_id: str) -> CashFlowDatasetSnapshot:
    return CashFlowSummaryService(
        storage=storage,
        data_dir=storage.connection_manager.quiesce_data_dir,
    ).build_dataset(
        account=account,
        nav_date=nav_date,
        run_id=run_id,
        start_year=2024,
    )


def _make_manager(storage: SqliteStorage, tmp_path: Path) -> PortfolioManager:
    manager = PortfolioManager.__new__(PortfolioManager)
    manager.storage = storage
    manager.nav_calculator = NavCalculator()
    manager.snapshot_service = SnapshotService(storage=storage, data_dir=tmp_path)
    manager.compensation = CompensationService(
        storage=storage,
        queue_file=tmp_path / "compensation_tasks.jsonl",
    )
    manager._print_nav_summary = Mock()
    return manager


def test_atomic_nav_dry_run_is_zero_write_and_real_write_commits_both(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(config, "get_bool", lambda key, default=False: False)

    storage = _make_storage(tmp_path)
    manager = _make_manager(storage, tmp_path)
    service = NavRecordService(manager=manager, storage=storage)
    nav_date = date(2026, 3, 19)
    valuation, normalized = _make_valuation(account="lx")

    # 1. dry_run=True writes nothing to SQLite or compensation_tasks.jsonl
    preview = service.record_nav(
        account="lx",
        valuation=valuation,
        nav_date=nav_date,
        persist=True,
        dry_run=True,
        run_id="run-dry-1",
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-dry-1"),
    )
    assert preview.details["snapshot_status"] == "planned"
    assert preview.details["snapshot_preview"]["to_create"] == 2
    assert storage.get_write_seq() == 0
    assert storage.get_nav_on_date("lx", nav_date) is None
    assert storage.list_holding_snapshots_fresh(account="lx", as_of="2026-03-19") == []
    assert not (tmp_path / "compensation_tasks.jsonl").exists()

    # 2. Real atomic write commits nav_history + holdings_snapshot in one tx
    ctx = NavWriteContext(
        status="final",
        writer="daily-nav-job",
        write_reason="scheduled_close",
        nav_date=nav_date,
        run_id="run-real-1",
    )
    authority = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-19",
        run_id="run-real-1",
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=normalized.target_digest(as_of="2026-03-19"),
    )
    recorded = service.record_nav(
        account="lx",
        valuation=valuation,
        nav_date=nav_date,
        persist=True,
        overwrite_existing=False,
        dry_run=False,
        run_id="run-real-1",
        nav_write_context=ctx,
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-real-1"),
        snapshot_write_authority=authority,
    )
    assert recorded.record_id
    assert recorded.details["snapshot_status"] == "complete"
    assert recorded.details["snapshot_persisted"] is True
    assert recorded.details["finality"]["status"] == "final"
    assert storage.get_write_seq() == 1
    assert not (tmp_path / "compensation_tasks.jsonl").exists()

    persisted_nav = storage.get_nav_on_date("lx", nav_date)
    assert persisted_nav is not None
    assert persisted_nav.record_id == recorded.record_id
    assert persisted_nav.details["snapshot_status"] == "complete"
    assert persisted_nav.details["finality"]["run_id"] == "run-real-1"

    snaps = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-03-19")
    assert len(snaps) == 2
    assert {s.asset_id for s in snaps} == {"AAPL", "CNY-CASH"}

    # 3. Duplicate date with overwrite_existing=False is refused by authority binding without modifying DB
    with pytest.raises(PermissionError, match="overwrite_existing=True required"):
        service.record_nav(
            account="lx",
            valuation=valuation,
            nav_date=nav_date,
            persist=True,
            overwrite_existing=False,
            dry_run=False,
            run_id="run-dup-1",
            nav_write_context=NavWriteContext(
                status="final",
                writer="daily-nav-job",
                write_reason="scheduled_close",
                nav_date=nav_date,
                run_id="run-dup-1",
            ),
            cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-dup-1"),
            snapshot_write_authority=SnapshotWriteAuthority(
                account="lx",
                as_of="2026-03-19",
                run_id="run-dup-1",
                issuer="daily-nav-job",
                overwrite_existing=False,
                confirmed=True,
                target_digest=normalized.target_digest(as_of="2026-03-19"),
            ),
        )
    assert storage.get_write_seq() == 1

    # 4. overwrite_existing=True atomically replaces NAV and exact snapshot set (deletes obsolete row)
    val2, norm2 = _make_valuation(
        account="lx",
        holdings=[
            Holding(
                record_id="hld_2",
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                asset_type=AssetType.CASH,
                account="lx",
                broker="IBKR",
                quantity=25000.0,
                currency="CNY",
                asset_class=AssetClass.CASH,
            )
        ],
        price_evidence={
            "CNY-CASH": {
                "price": "1",
                "cny_price": "1",
                "currency": "CNY",
                "source": "fixed",
                "fetched_at": "2026-03-19T08:40:00Z",
            }
        },
    )
    overwritten = service.record_nav(
        account="lx",
        valuation=val2,
        nav_date=nav_date,
        persist=True,
        overwrite_existing=True,
        dry_run=False,
        run_id="run-overwrite-1",
        nav_write_context=NavWriteContext(
            status="final",
            writer="daily-nav-job",
            write_reason="overwrite_refresh",
            nav_date=nav_date,
            run_id="run-overwrite-1",
        ),
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-overwrite-1"),
        snapshot_write_authority=SnapshotWriteAuthority(
            account="lx",
            as_of="2026-03-19",
            run_id="run-overwrite-1",
            issuer="daily-nav-job",
            overwrite_existing=True,
            confirmed=True,
            target_digest=norm2.target_digest(as_of="2026-03-19"),
        ),
    )
    assert overwritten.record_id == recorded.record_id
    assert overwritten.total_value == 25000.0
    assert storage.get_write_seq() == 2
    snaps_after = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-03-19")
    assert len(snaps_after) == 1
    assert snaps_after[0].asset_id == "CNY-CASH"
    assert snaps_after[0].market_value_cny == 25000.0


def test_atomic_nav_mid_transaction_failure_rolls_back_snapshots_nav_and_write_seq(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(config, "get_bool", lambda key, default=False: False)

    storage = _make_storage(tmp_path)
    manager = _make_manager(storage, tmp_path)
    service = NavRecordService(manager=manager, storage=storage)
    nav_date = date(2026, 3, 20)
    valuation, normalized = _make_valuation(account="lx")

    original_atomic = storage.persist_nav_and_snapshot_atomic

    def failing_atomic(**kwargs):
        def _boom(conn):
            # Inside the transaction, holdings_snapshot rows have already been inserted!
            in_tx_count = conn.execute(
                "SELECT COUNT(*) FROM holdings_snapshot WHERE account = 'lx' AND as_of = '2026-03-20'"
            ).fetchone()[0]
            assert in_tx_count == 2
            raise RuntimeError("simulated crash after holdings_snapshot insert")

        return original_atomic(**kwargs, after_snapshot_hook=_boom)

    monkeypatch.setattr(storage, "persist_nav_and_snapshot_atomic", failing_atomic)

    ctx = NavWriteContext(
        status="final",
        writer="daily-nav-job",
        write_reason="scheduled_close",
        nav_date=nav_date,
        run_id="run-crash-1",
    )
    authority = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-20",
        run_id="run-crash-1",
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=normalized.target_digest(as_of="2026-03-20"),
    )
    with pytest.raises(RuntimeError, match="simulated crash after holdings_snapshot insert"):
        service.record_nav(
            account="lx",
            valuation=valuation,
            nav_date=nav_date,
            persist=True,
            overwrite_existing=False,
            dry_run=False,
            run_id="run-crash-1",
            nav_write_context=ctx,
            cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-crash-1"),
            snapshot_write_authority=authority,
        )

    # Full rollback: zero nav_history rows, zero holdings_snapshot rows, write_seq untouched!
    assert storage.get_nav_on_date("lx", nav_date) is None
    assert storage.list_holding_snapshots_fresh(account="lx", as_of="2026-03-20") == []
    assert storage.get_write_seq() == 0


def test_atomic_nav_detects_snapshot_base_drift_and_supports_closed_nav(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(config, "get_bool", lambda key, default=False: False)

    storage = _make_storage(tmp_path)
    manager = _make_manager(storage, tmp_path)
    service = NavRecordService(manager=manager, storage=storage)
    nav_date = date(2026, 3, 21)
    valuation, normalized = _make_valuation(account="lx")

    # Plan against empty snapshots, then inject an out-of-band snapshot before atomic commit
    plan = manager.snapshot_service.plan_exact_set(
        account="lx",
        as_of="2026-03-21",
        normalized_valuation=normalized,
    )
    authority = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-21",
        run_id="run-drift-1",
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=normalized.target_digest(as_of="2026-03-21"),
    )
    bound = manager.snapshot_service.bind_authority(
        authority=authority,
        plan=plan,
        dry_run=False,
    )
    # Concurrent snapshot insert creates drift
    storage.batch_upsert_holding_snapshots([
        HoldingSnapshot(
            as_of="2026-03-21",
            account="lx",
            asset_id="INTRUDER",
            broker="IBKR",
            quantity=1.0,
            currency="CNY",
            price=10.0,
            cny_price=10.0,
            market_value_cny=10.0,
            dedup_key=snapshot_dedup_key(
                account="lx",
                as_of="2026-03-21",
                broker="IBKR",
                asset_id="INTRUDER",
            ),
        )
    ])
    seq_before = storage.get_write_seq()
    real_nav = NAVHistory(
        date=nav_date,
        account="lx",
        total_value=20000.0,
        cash_value=6000.0,
        stock_value=14000.0,
        shares=20000.0,
        nav=1.0,
    )
    complete_evidence = manager.snapshot_service.evidence(
        normalized_valuation=normalized,
        plan=plan,
        authority=bound,
        status="complete",
    )
    valid_complete_details = {
        "snapshot_evidence": complete_evidence,
        "snapshot_persisted": True,
        "snapshot_status": "complete",
        "snapshot_digest": plan.row_digest,
        "snapshot_plan_digest": plan.plan_digest,
    }
    preview_drift = storage.preview_nav_write(real_nav, overwrite_existing=False)
    with pytest.raises(SnapshotSetConflictError):
        storage.persist_nav_and_snapshot_atomic(
            nav_record=real_nav,
            complete_details=valid_complete_details,
            plan=plan,
            authority=bound,
            overwrite_existing=False,
            expected_nav_baseline=preview_drift["nav_baseline"],
        )
    assert storage.get_nav_on_date("lx", nav_date) is None
    assert storage.get_write_seq() == seq_before

    # Closed NAV atomic path
    closed_date = date(2026, 3, 22)
    closed_target = ClosedNavTarget.build(total_value=100, cash_value=100, non_cash_value=0)
    closed_norm = NormalizedValuationSnapshot.from_closed_input(
        closed_target,
        account="lx",
        source_provenance={"run_id": "run-closed-1"},
    )
    closed_auth = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-22",
        run_id="run-closed-1",
        issuer="close-nav",
        overwrite_existing=False,
        confirmed=True,
        target_digest=closed_norm.target_digest(as_of="2026-03-22"),
    )
    closed_nav = service.record_closed_nav(
        account="lx",
        nav_date=closed_date,
        total_value=100,
        cash_value=100,
        stock_value=0,
        cash_flow_dataset=_make_dataset(storage, "lx", closed_date, "run-closed-1"),
        run_id="run-closed-1",
        overwrite_existing=False,
        dry_run=False,
        normalized_valuation=closed_norm,
        snapshot_write_authority=closed_auth,
    )
    assert closed_nav.details["status"] == "CLOSED"
    assert closed_nav.details["snapshot_status"] == "complete"
    assert closed_nav.details["finality"]["status"] == "closed"
    assert storage.get_nav_on_date("lx", closed_date).details["finality"]["run_id"] == "run-closed-1"
    assert storage.list_holding_snapshots_fresh(account="lx", as_of="2026-03-22") == []


def test_finding_03_global_lock_order_nav_before_account_no_deadlock(tmp_path, monkeypatch):
    """Finding 03: NAV write, cash_restatement, nav patch, and compensation follow nav -> account lock order."""
    from contextlib import contextmanager
    import json
    from types import SimpleNamespace
    from src.app.compensation_service import CompensationService
    from src.maintenance.nav_history_repair import cash_restatement, patch as nav_patch
    from src.process_lock import account_lock_key, nav_history_lock_key, process_lock

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    storage = _make_storage(tmp_path)

    # 1. Reentrant nav-history-write lock reuse in same thread while holding account lock
    #    (outer: nav -> account; inner repository: nav) never deadlocks!
    storage.accounts.create_account(account_id="lx", display_name="LX")
    nav_date = date(2026, 5, 1)
    storage.write_nav_record(
        NAVHistory(
            date=nav_date,
            account="lx",
            total_value=150.0,
            cash_value=100.0,
            stock_value=50.0,
            shares=150.0,
            nav=1.0,
            details={"seed": True},
        ),
        overwrite_existing=False,
    )
    saved_nav = storage.get_nav_on_date("lx", nav_date)
    assert saved_nav is not None and saved_nav.record_id

    with process_lock(nav_history_lock_key(), data_dir=tmp_path):
        with process_lock(account_lock_key("lx"), data_dir=tmp_path):
            # Inner patch_nav_details acquires nav_history_lock_key() -> reuses outer lock!
            storage.patch_nav_details(saved_nav.record_id, {"seed": True, "patched": True})
            assert storage.get_nav_on_date("lx", nav_date).details["patched"] is True

    # 2. Verify cash_restatement.main lock order is nav-history-write BEFORE sorted account-write
    events: list[tuple[str, str]] = []

    @contextmanager
    def record_lock(key, **kwargs):
        events.append(("enter", str(key)))
        try:
            yield
        finally:
            events.append(("exit", str(key)))

    monkeypatch.setattr(cash_restatement, "process_lock", record_lock)
    monkeypatch.setattr(
        cash_restatement,
        "create_nav_repair_context",
        lambda account: SimpleNamespace(account=account, storage=storage),
    )
    monkeypatch.setattr(cash_restatement, "verify_series", lambda *a, **kw: {})
    monkeypatch.setattr(cash_restatement, "execute", lambda *a, **kw: None)

    plan_payload = [
        {"account": "zb", "start": "2026-05-01", "targets": [], "before_series": [], "snapshot_sha256": "x"},
        {"account": "aa", "start": "2026-05-01", "targets": [], "before_series": [], "snapshot_sha256": "x"},
    ]
    plan_file = tmp_path / "restatement_plan.json"
    plan_digest = cash_restatement.digest(plan_payload)
    plan_file.write_text(
        json.dumps({"digest": plan_digest, "plan": plan_payload}),
        encoding="utf-8",
    )
    import sys

    monkeypatch.setattr(
        sys,
        "argv",
        ["cash_restatement", "rollback", "--plan", str(plan_file), "--expected-digest", plan_digest],
    )
    cash_restatement.main()
    enters = [k for op, k in events if op == "enter"]
    assert enters == [nav_history_lock_key(), account_lock_key("aa"), account_lock_key("zb")]

    # 3. Verify nav_history_repair/patch.py acquires nav-history-write BEFORE account-write
    patch_events: list[tuple[str, str]] = []

    @contextmanager
    def record_patch_lock(key, **kwargs):
        patch_events.append(("enter", str(key)))
        try:
            yield
        finally:
            patch_events.append(("exit", str(key)))

    monkeypatch.setattr(nav_patch, "process_lock", record_patch_lock)
    monkeypatch.setattr(nav_patch, "_apply_journal_locked", lambda **kw: {"status": "ok"})
    monkeypatch.setattr(nav_patch, "_rollback_journal_locked", lambda **kw: {"status": "ok"})
    fake_ctx = SimpleNamespace(account="lx")
    nav_patch._apply_journal(context=fake_ctx, journal_path=tmp_path / "j.jsonl", resume=False)
    nav_patch._rollback_journal(context=fake_ctx, journal_path=tmp_path / "j.jsonl")
    patch_enters = [k for op, k in patch_events if op == "enter"]
    assert patch_enters[0] == nav_history_lock_key()
    assert patch_enters[1] == account_lock_key("lx")
    assert patch_enters[3] == nav_history_lock_key()
    assert patch_enters[4] == account_lock_key("lx")

    # 4. Verify CompensationService.retry_task acquires nav-history-write BEFORE account-write
    #    when task contains HOLDINGS_SNAPSHOT_TARGET_SET
    comp_events: list[tuple[str, str]] = []

    @contextmanager
    def record_comp_lock(key, **kwargs):
        comp_events.append(("enter", str(key)))
        try:
            yield
        finally:
            comp_events.append(("exit", str(key)))

    import src.app.compensation_service as comp_mod

    monkeypatch.setattr(comp_mod, "process_lock", record_comp_lock)
    comp = CompensationService(storage=storage, queue_file=tmp_path / "comp.jsonl")
    task = comp.record(
        operation_type="NAV_HOLDINGS_SNAPSHOT_TARGET_SET",
        account="lx",
        payload={"targets": [{"type": "HOLDINGS_SNAPSHOT_TARGET_SET", "account": "lx"}]},
        error="prepared",
        task_id="comp_lock_order_1",
    )
    monkeypatch.setattr(comp, "_apply_target", lambda target: {"status": "applied"})
    comp_events.clear()
    retry_res = comp.retry(task.task_id, confirm=True)
    assert retry_res["success"] is True
    comp_enters = [
        k for op, k in comp_events
        if op == "enter" and not k.startswith("compensation-log:")
    ]
    assert comp_enters[:3] == [
        nav_history_lock_key(),
        account_lock_key("lx"),
        f"compensation:{task.task_id}",
    ]


def test_finding_07_official_nav_preserves_12_decimal_fund_holding_and_snapshot(tmp_path, monkeypatch):
    """Finding 07: fund quantity 0.000000004999 @ 100,000,000 CNY + cash 100 -> total 100.50 & complete."""
    from decimal import Decimal
    from src.app.valuation_service import ValuationService

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(config, "get_bool", lambda key, default=False: False)

    storage = _make_storage(tmp_path)
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="天天基金",
        asset_id="000001.OF",
        asset_name="Tiny High NAV Fund",
        asset_type="fund",
        quantity=Decimal("0.000000004999"),
        currency="CNY",
    )
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="天天基金",
        asset_id="CNY-CASH",
        asset_name="CNY Cash",
        asset_type="cash",
        quantity=Decimal("100.00"),
        currency="CNY",
    )

    manager = _make_manager(storage, tmp_path)
    val_service = ValuationService(manager=manager, storage=storage, price_fetcher=None)
    normalized = val_service.calculate_normalized_valuation(
        account="lx",
        fetch_prices=False,
        price_snapshot={
            "000001.OF": {"price": 100000000, "cny_price": 100000000, "currency": "CNY", "source": "fixed"},
            "CNY-CASH": {"price": 1, "cny_price": 1, "currency": "CNY", "source": "cash"},
        },
        holdings_provenance={"source": "sqlite_test"},
    )
    valuation = normalized.to_portfolio_valuation()
    assert valuation.total_value_cny == pytest.approx(100.50)

    service = NavRecordService(manager=manager, storage=storage)
    nav_date = date(2026, 5, 18)
    auth = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-05-18",
        run_id="run-finding-07",
        issuer="nav-record",
        overwrite_existing=False,
        confirmed=True,
        target_digest=normalized.target_digest(as_of="2026-05-18"),
    )
    persisted = service.record_nav(
        account="lx",
        valuation=valuation,
        nav_date=nav_date,
        persist=True,
        run_id="run-finding-07",
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-finding-07"),
        normalized_valuation=normalized,
        snapshot_write_authority=auth,
    )
    assert persisted is not None
    persisted_nav = storage.get_nav_on_date("lx", nav_date)
    assert persisted_nav is not None
    assert persisted_nav.total_value == pytest.approx(100.50)
    assert persisted_nav.details["snapshot_status"] == "complete"

    snaps = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-05-18")
    assert {s.asset_id for s in snaps} == {"000001.OF", "CNY-CASH"}
    fund_snap = next(s for s in snaps if s.asset_id == "000001.OF")
    assert fund_snap.exact_quantity == Decimal("0.000000004999")
    assert fund_snap.market_value_cny == pytest.approx(0.50)


def test_finding_13_and_14_atomic_nav_exact_baseline_and_authority_enforcement(tmp_path, monkeypatch):
    """Findings 13 & 14: reject drift even to target, reject NAV baseline drift, enforce authority overwrite & evidence."""
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(config, "get_bool", lambda key, default=False: False)

    storage = _make_storage(tmp_path)
    manager = _make_manager(storage, tmp_path)
    nav_date = date(2026, 5, 20)
    valuation, normalized = _make_valuation(account="lx")

    # Finding 13a: Plan against empty snapshots, then pre-insert plan.desired[0] before commit -> MUST FAIL!
    plan = manager.snapshot_service.plan_exact_set(
        account="lx",
        as_of="2026-05-20",
        normalized_valuation=normalized,
    )
    authority = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-05-20",
        run_id="run-f13-1",
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=normalized.target_digest(as_of="2026-05-20"),
    )
    bound = manager.snapshot_service.bind_authority(
        authority=authority,
        plan=plan,
        dry_run=False,
    )
    complete_evidence = manager.snapshot_service.evidence(
        normalized_valuation=normalized,
        plan=plan,
        authority=bound,
        status="complete",
    )
    complete_details = {
        "finality": {"writer": "daily-nav-job", "run_id": "run-f13-1"},
        "snapshot_evidence": complete_evidence,
        "snapshot_persisted": True,
        "snapshot_status": "complete",
        "snapshot_digest": plan.row_digest,
        "snapshot_plan_digest": plan.plan_digest,
    }
    real_nav = NAVHistory(
        date=nav_date,
        account="lx",
        total_value=20000.0,
        cash_value=6000.0,
        stock_value=14000.0,
        shares=20000.0,
        nav=1.0,
        details={"finality": {"writer": "daily-nav-job", "run_id": "run-f13-1"}},
    )
    preview = storage.preview_nav_write(real_nav, overwrite_existing=False)
    # Drift to exact target row plan.desired[0]
    storage.batch_upsert_holding_snapshots([plan.desired[0]])
    seq_before = storage.get_write_seq()
    with pytest.raises(SnapshotSetConflictError):
        storage.persist_nav_and_snapshot_atomic(
            nav_record=real_nav,
            complete_details=complete_details,
            plan=plan,
            authority=bound,
            overwrite_existing=False,
            expected_nav_baseline=preview["nav_baseline"],
        )
    assert storage.get_write_seq() == seq_before
    assert storage.get_nav_on_date("lx", nav_date) is None

    # Clean date for legitimate commit, then test Finding 14 (direct call cannot escalate overwrite or wipe details)
    nav_date_2 = date(2026, 5, 21)
    plan2 = manager.snapshot_service.plan_exact_set(
        account="lx",
        as_of="2026-05-21",
        normalized_valuation=normalized,
    )
    auth2 = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-05-21",
        run_id="run-f14-1",
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=normalized.target_digest(as_of="2026-05-21"),
    )
    bound2 = manager.snapshot_service.bind_authority(authority=auth2, plan=plan2, dry_run=False)
    ev2 = manager.snapshot_service.evidence(
        normalized_valuation=normalized,
        plan=plan2,
        authority=bound2,
        status="complete",
    )
    details2 = {
        "finality": {"writer": "daily-nav-job", "run_id": "run-f14-1"},
        "snapshot_evidence": ev2,
        "snapshot_persisted": True,
        "snapshot_status": "complete",
        "snapshot_digest": plan2.row_digest,
        "snapshot_plan_digest": plan2.plan_digest,
    }
    nav2 = NAVHistory(
        date=nav_date_2,
        account="lx",
        total_value=20000.0,
        cash_value=6000.0,
        stock_value=14000.0,
        shares=20000.0,
        nav=1.0,
        details={"finality": {"writer": "daily-nav-job", "run_id": "run-f14-1"}},
    )
    preview2 = storage.preview_nav_write(nav2, overwrite_existing=False)
    storage.persist_nav_and_snapshot_atomic(
        nav_record=nav2,
        complete_details=details2,
        plan=plan2,
        authority=bound2,
        overwrite_existing=False,
        expected_nav_baseline=preview2["nav_baseline"],
    )
    seq_after_commit = storage.get_write_seq()

    # Finding 14a: Reusing overwrite_existing=False authority with overwrite_existing=True MUST raise PermissionError
    forged_nav = nav2.model_copy(update={"total_value": 888.0})
    live_baseline_2 = storage.preview_nav_write(forged_nav, overwrite_existing=True)["nav_baseline"]
    with pytest.raises(PermissionError, match="overwrite_existing"):
        storage.persist_nav_and_snapshot_atomic(
            nav_record=forged_nav,
            complete_details=details2,
            plan=plan2,
            authority=bound2,
            overwrite_existing=True,
            expected_nav_baseline=live_baseline_2,
        )
    # Finding 14b: Empty complete_details MUST be rejected and cannot wipe finality
    with pytest.raises(ValueError, match="complete_details"):
        storage.persist_nav_and_snapshot_atomic(
            nav_record=forged_nav,
            complete_details={},
            plan=plan2,
            authority=bound2,
            expected_nav_baseline=preview2["nav_baseline"],
        )
    assert storage.get_write_seq() == seq_after_commit
    persisted2 = storage.get_nav_on_date("lx", nav_date_2)
    assert persisted2.total_value == pytest.approx(20000.0)
    assert persisted2.details["finality"]["run_id"] == "run-f14-1"

    # Finding 13b: Under overwrite_existing=True, NAV content drift between preview and commit MUST abort!
    plan_ov = manager.snapshot_service.plan_exact_set(
        account="lx",
        as_of="2026-05-21",
        normalized_valuation=normalized,
    )
    auth_ov = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-05-21",
        run_id="run-f13-ov",
        issuer="daily-nav-job",
        overwrite_existing=True,
        confirmed=True,
        target_digest=normalized.target_digest(as_of="2026-05-21"),
    )
    bound_ov = manager.snapshot_service.bind_authority(authority=auth_ov, plan=plan_ov, dry_run=False)
    ev_ov = manager.snapshot_service.evidence(
        normalized_valuation=normalized,
        plan=plan_ov,
        authority=bound_ov,
        status="complete",
    )
    details_ov = {
        "finality": {"writer": "daily-nav-job", "run_id": "run-f13-ov"},
        "snapshot_evidence": ev_ov,
        "snapshot_persisted": True,
        "snapshot_status": "complete",
        "snapshot_digest": plan_ov.row_digest,
        "snapshot_plan_digest": plan_ov.plan_digest,
    }
    nav_ov = nav2.model_copy(
        update={
            "total_value": 21000.0,
            "details": {"finality": {"writer": "daily-nav-job", "run_id": "run-f13-ov"}},
        }
    )
    preview_ov = storage.preview_nav_write(nav_ov, overwrite_existing=True)
    # Out-of-band modification of NAV row between preview and commit
    storage.patch_nav_details(persisted2.record_id, {**persisted2.details, "out_of_band": True})
    seq_before_ov = storage.get_write_seq()
    with pytest.raises(SnapshotSetConflictError, match="nav_history baseline changed"):
        storage.persist_nav_and_snapshot_atomic(
            nav_record=nav_ov,
            complete_details=details_ov,
            plan=plan_ov,
            authority=bound_ov,
            overwrite_existing=True,
            expected_nav_baseline=preview_ov["nav_baseline"],
        )
    assert storage.get_write_seq() == seq_before_ov

    # Finding 13c: Omitting expected_nav_baseline or passing None/malformed baseline MUST fail with zero writes
    with pytest.raises(TypeError, match="expected_nav_baseline"):
        storage.persist_nav_and_snapshot_atomic(
            nav_record=nav_ov,
            complete_details=details_ov,
            plan=plan_ov,
            authority=bound_ov,
            overwrite_existing=True,
        )
    for bad_baseline in (
        None,
        {},
        {"exists": False},
        {"exists": False, "record_id": "rec_1", "content_digest": None},
        {"exists": True, "record_id": "", "content_digest": "a" * 64},
        {"exists": True, "record_id": "rec_1", "content_digest": "not-sha256"},
        {"exists": "yes", "record_id": "rec_1", "content_digest": "a" * 64},
        {"exists": False, "record_id": None, "content_digest": None, "extra": 1},
    ):
        with pytest.raises(ValueError, match="expected_nav_baseline|baseline"):
            storage.persist_nav_and_snapshot_atomic(
                nav_record=nav_ov,
                complete_details=details_ov,
                plan=plan_ov,
                authority=bound_ov,
                overwrite_existing=True,
                expected_nav_baseline=bad_baseline,  # type: ignore[arg-type]
            )
    assert storage.get_write_seq() == seq_before_ov
    still_live = storage.get_nav_on_date("lx", nav_date_2)
    assert still_live is not None
    assert still_live.details.get("out_of_band") is True


def test_finding_03_feishu_nav_and_maintenance_share_lock_order_without_deadlock(tmp_path, monkeypatch):
    """Finding 03: Feishu NAV writes and maintenance _apply_journal use identical nav -> account lock order."""
    import threading
    from contextlib import contextmanager
    from types import SimpleNamespace
    from src.feishu_storage import FeishuStorage
    from src.maintenance.nav_history_repair import patch as nav_patch
    from src.process_lock import account_lock_key, nav_history_lock_key, process_lock

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)

    # 1. Verify recorded lock acquisition order on non-atomic (Feishu) backend
    feishu_locks: list[str] = []

    @contextmanager
    def record_lock(key, **kw):
        feishu_locks.append(str(key))
        yield

    monkeypatch.setattr("src.app.nav_record_service.process_lock", record_lock)
    fake_feishu_storage = SimpleNamespace(supports_atomic_nav_snapshot=False)
    service_order = NavRecordService(manager=SimpleNamespace(), storage=fake_feishu_storage)
    with service_order._nav_write_locks("lx"):
        pass
    assert feishu_locks == [nav_history_lock_key(), account_lock_key("lx")]

    # 2. Real two-thread concurrency with real file locks: Feishu _write_nav vs _apply_journal
    monkeypatch.setattr("src.app.nav_record_service.process_lock", process_lock)

    class _OfflineFeishuClient:
        def __init__(self):
            self.rows = []

        def list_records(self, table_name, **_kw):
            return list(self.rows)

        def create_record(self, table_name, fields):
            rec_id = f"rec_feishu_{len(self.rows) + 1}"
            self.rows.append({"record_id": rec_id, "fields": dict(fields)})
            return rec_id

        def update_record(self, table_name, record_id, fields):
            for row in self.rows:
                if row["record_id"] == record_id:
                    row["fields"].update(fields)
                    return

    feishu_storage = FeishuStorage(client=_OfflineFeishuClient())
    nav_service = NavRecordService(manager=SimpleNamespace(), storage=feishu_storage)
    nav_obj = NAVHistory(
        date=date(2026, 6, 1),
        account="lx",
        total_value=1000.0,
        cash_value=1000.0,
        stock_value=0.0,
        shares=1000.0,
        nav=1.0,
    )
    journal_path = tmp_path / "feishu_repair.jsonl"
    journal_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(nav_patch, "_apply_journal_locked", lambda **_kw: {"status": "completed"})
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def run_feishu_nav():
        try:
            barrier.wait(timeout=5)
            for _ in range(5):
                with nav_service._nav_write_locks("lx"):
                    nav_service._write_nav(
                        nav_obj,
                        overwrite_existing=True,
                        dry_run=True,
                        use_bulk_persist=False,
                    )
        except Exception as exc:
            errors.append(exc)

    def run_maintenance_apply():
        try:
            barrier.wait(timeout=5)
            for _ in range(5):
                res = nav_patch._apply_journal(
                    context=SimpleNamespace(account="lx"),
                    journal_path=journal_path,
                    resume=False,
                )
                assert res["status"] == "completed"
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run_feishu_nav)
    t2 = threading.Thread(target=run_maintenance_apply)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert not t1.is_alive() and not t2.is_alive(), "Feishu NAV and maintenance deadlocked!"
    assert errors == []


def test_finding_07_official_preflight_preserves_half_cent_boundary_through_atomic_nav(tmp_path, monkeypatch):
    """Finding 07: Official preflight -> ValidatedHoldingsSnapshot -> ValuationService -> record_nav preserves 12dp."""
    from datetime import UTC, datetime
    from decimal import Decimal
    from src.app.holdings_nav_preflight_service import ValidatedHoldingsSnapshot
    from src.app.holdings_reconciliation_service import HoldingsReconciliationEvaluation
    from src.app.holdings_validation import HoldingsValidator
    from src.app.valuation_service import ValuationService

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(config, "get_bool", lambda key, default=False: False)

    storage = _make_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="天天基金",
        asset_id="000001.OF",
        asset_name="华夏成长",
        asset_type="cn_fund",
        quantity="1000000.004999999999",
        currency="CNY",
        asset_class="中国资产",
        avg_cost="1.00000000",
    )

    raw_records = storage.get_raw_holdings(account="lx")
    assert len(raw_records) == 1
    report = HoldingsValidator().validate(raw_records)
    assert report.blocking_count == 0
    evaluation = HoldingsReconciliationEvaluation(
        report=report,
        account="lx",
        record_id=None,
        evidence_by_account={},
    )
    validated = ValidatedHoldingsSnapshot.from_evaluation(
        account="lx",
        records=raw_records,
        evaluation=evaluation,
        source_fetch_time=datetime(2026, 6, 15, 8, 30, tzinfo=UTC),
        source_mode="sqlite",
    )
    valuation_holdings = validated.to_valuation_holdings()
    assert len(valuation_holdings) == 1
    assert valuation_holdings[0].exact_quantity == Decimal("1000000.004999999999")

    manager = _make_manager(storage, tmp_path)
    val_svc = ValuationService(manager=manager, storage=storage, price_fetcher=None)
    normalized = val_svc.calculate_normalized_valuation(
        account="lx",
        fetch_prices=False,
        holdings=valuation_holdings,
        price_snapshot={
            "000001.OF": {
                "price": Decimal("1"),
                "cny_price": Decimal("1"),
                "currency": "CNY",
                "source": "test",
            }
        },
        holdings_provenance=validated.provenance(),
    )
    assert normalized.total_value == Decimal("1000000.00")

    nav_date = date(2026, 6, 15)
    run_id = "run-f07-half-cent"
    authority = SnapshotWriteAuthority(
        account="lx",
        as_of=nav_date.isoformat(),
        run_id=run_id,
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=normalized.target_digest(as_of=nav_date.isoformat()),
    )
    nav_svc = NavRecordService(manager=manager, storage=storage)
    recorded = nav_svc.record_nav(
        account="lx",
        valuation=normalized.to_portfolio_valuation(),
        nav_date=nav_date,
        persist=True,
        overwrite_existing=False,
        dry_run=False,
        run_id=run_id,
        nav_write_context=NavWriteContext(
            status="final",
            writer="daily-nav-job",
            write_reason="canonical_daily_nav_job",
            nav_date=nav_date,
            run_id=run_id,
        ),
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, run_id),
        normalized_valuation=normalized,
        snapshot_write_authority=authority,
    )
    assert recorded.total_value == pytest.approx(1000000.00)
    assert recorded.details["snapshot_status"] == "complete"
    with storage.connection_manager.read_connection() as conn:
        nav_row = conn.execute(
            "SELECT total_value FROM nav_history WHERE account = 'lx' AND date = '2026-06-15'"
        ).fetchone()
        snap_row = conn.execute(
            "SELECT quantity, market_value_cny FROM holdings_snapshot WHERE account = 'lx' AND as_of = '2026-06-15'"
        ).fetchone()
    assert Decimal(nav_row["total_value"]) == Decimal("1000000")
    assert snap_row["quantity"] == "1000000.004999999999"
    assert Decimal(snap_row["market_value_cny"]) == Decimal("1000000")


def test_finding_24_snapshot_exports_preserve_exact_precision_and_local_digest_roundtrips(tmp_path, monkeypatch):
    """Finding 24: list_holding_snapshots_raw_since and local snapshot JSON preserve exact tail digits."""
    import json
    from decimal import Decimal
    from src.domain.snapshot_contracts import snapshot_digest
    from src.maintenance.nav_history_repair import cash_restatement

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    storage = _make_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")

    snap_1 = HoldingSnapshot(
        as_of="2026-06-20",
        account="lx",
        asset_id="000001.OF",
        broker="天天基金",
        quantity=Decimal("123456789012.123456789012"),
        currency="CNY",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("123456789012.12"),
        dedup_key=snapshot_dedup_key(
            account="lx",
            as_of="2026-06-20",
            broker="天天基金",
            asset_id="000001.OF",
        ),
        avg_cost=Decimal("10.12345678"),
    )
    storage.batch_upsert_holding_snapshots([snap_1], dry_run=False)
    fresh_1 = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-20")
    raw_1 = storage.list_holding_snapshots_raw_since(account="lx", start_as_of="2026-06-01")
    assert raw_1[0]["record_id"] == fresh_1[0].record_id
    assert raw_1[0]["quantity"] == "123456789012.123456789012"
    assert raw_1[0]["avg_cost"] == "10.12345678"
    hash_1 = cash_restatement.snapshot_hash(raw_1)

    # Local snapshot JSON must self-verify its v2 digest on full round-trip
    manager = _make_manager(storage, tmp_path)
    manager.snapshot_service._write_local_snapshot(
        account="lx",
        as_of="2026-06-20",
        snapshots=fresh_1,
    )
    local_file = tmp_path / "holdings_snapshot" / "lx" / "2026-06-20.json"
    local_payload = json.loads(local_file.read_text(encoding="utf-8"))
    assert local_payload["snapshots"][0]["quantity"] == "123456789012.123456789012"
    assert local_payload["snapshots"][0]["avg_cost"] == "10.12345678"
    reconstructed = [HoldingSnapshot(**row) for row in local_payload["snapshots"]]
    assert reconstructed[0].exact_quantity == Decimal("123456789012.123456789012")
    assert reconstructed[0].exact_avg_cost == Decimal("10.12345678")
    assert snapshot_digest(reconstructed) == local_payload["digest"]

    # Mutate only the 12th decimal digit (012 -> 013): cent-level market value unchanged, hash MUST differ!
    snap_2 = HoldingSnapshot(
        as_of="2026-06-20",
        account="lx",
        asset_id="000001.OF",
        broker="天天基金",
        quantity=Decimal("123456789012.123456789013"),
        currency="CNY",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("123456789012.12"),
        dedup_key=snapshot_dedup_key(
            account="lx",
            as_of="2026-06-20",
            broker="天天基金",
            asset_id="000001.OF",
        ),
        avg_cost=Decimal("10.12345678"),
    )
    storage.batch_upsert_holding_snapshots([snap_2], dry_run=False)
    raw_2 = storage.list_holding_snapshots_raw_since(account="lx", start_as_of="2026-06-01")
    assert raw_2[0]["quantity"] == "123456789012.123456789013"
    hash_2 = cash_restatement.snapshot_hash(raw_2)
    assert hash_2 != hash_1

    # Verify cash_restatement MMF price comparison accepts canonical string "1" from SQLite export
    mmf_snap = HoldingSnapshot(
        as_of="2026-06-20",
        account="lx",
        asset_id="CNY-MMF",
        broker="富途",
        quantity=Decimal("100.00"),
        currency="CNY",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("100.00"),
        dedup_key=snapshot_dedup_key(
            account="lx",
            as_of="2026-06-20",
            broker="富途",
            asset_id="CNY-MMF",
        ),
    )
    storage.batch_upsert_holding_snapshots([snap_2, mmf_snap], dry_run=False)
    raw_with_mmf = storage.list_holding_snapshots_raw_since(account="lx", start_as_of="2026-06-20")
    mmf_rows = [s for s in raw_with_mmf if s["asset_id"] == "CNY-MMF" and s["broker"] == "富途"]
    assert len(mmf_rows) == 1
    assert Decimal(str(mmf_rows[0]["price"])) == Decimal("1")
    assert Decimal(str(mmf_rows[0]["cny_price"])) == Decimal("1")


def test_finding_32_sqlite_nav_preview_shows_exact_snapshot_fields(tmp_path, monkeypatch):
    """Finding 32: SQLite official NAV dry-run snapshot_preview matches exact persisted create/update/clear fields."""
    from decimal import Decimal
    from src.storage.sqlite.connection import canonical_decimal_text

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    storage = _make_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    manager = _make_manager(storage, tmp_path)
    service = NavRecordService(manager=manager, storage=storage)
    nav_date = date(2026, 3, 19)

    exact_qty = Decimal("12345.123456789123")
    exact_cost_1 = Decimal("1.23456789")
    exact_cost_2 = Decimal("1.23456788")
    price_ev = {
        "AAPL": {
            "price": "1",
            "cny_price": "1",
            "currency": "CNY",
            "source": "test_provider",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
    }

    def _build_val(avg_cost: Decimal | None):
        return _make_valuation(
            account="lx",
            holdings=[
                Holding(
                    record_id="hld_aapl",
                    asset_id="AAPL",
                    asset_name="Apple",
                    asset_type=AssetType.US_STOCK,
                    account="lx",
                    broker="IBKR",
                    quantity=exact_qty,
                    avg_cost=avg_cost,
                    currency="CNY",
                    asset_class=AssetClass.US_ASSET,
                )
            ],
            price_evidence=price_ev,
        )

    def _ctx(run_id: str) -> NavWriteContext:
        return NavWriteContext(
            status="final",
            writer="daily-nav-job",
            write_reason="scheduled_close",
            nav_date=nav_date,
            run_id=run_id,
        )

    # 1. Dry-run create preview displays exact Decimal strings matching committed values
    val1, norm1 = _build_val(exact_cost_1)
    seq_0 = storage.get_write_seq()
    prev_create = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val1,
        normalized_valuation=norm1,
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-f32-1"),
        persist=True,
        dry_run=True,
        overwrite_existing=False,
        run_id="run-f32-1",
    )
    assert storage.get_write_seq() == seq_0
    sp_create = prev_create.details["snapshot_preview"]
    assert sp_create["to_create"] == 1
    sample_create_fields = sp_create["create_sample"][0]["fields"]
    assert sample_create_fields["quantity"] == "12345.123456789123"
    assert sample_create_fields["avg_cost"] == "1.23456789"
    assert sample_create_fields["price"] == "1"
    assert sample_create_fields["cny_price"] == "1"
    assert sample_create_fields["market_value_cny"] == "12345.12"

    # Commit create and compare every field against fresh SQLite readback
    auth1_real = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-19",
        run_id="run-f32-1",
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=norm1.target_digest(as_of="2026-03-19"),
    )
    committed_1 = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val1,
        normalized_valuation=norm1,
        snapshot_write_authority=auth1_real,
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-f32-1"),
        persist=True,
        dry_run=False,
        overwrite_existing=False,
        run_id="run-f32-1",
        nav_write_context=_ctx("run-f32-1"),
    )
    assert committed_1.details["snapshot_digest"] == sp_create["row_digest"]
    fresh_1 = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-03-19")[0]
    assert canonical_decimal_text(fresh_1.exact_quantity, field_name="quantity") == sample_create_fields["quantity"]
    assert canonical_decimal_text(fresh_1.exact_avg_cost, field_name="avg_cost") == sample_create_fields["avg_cost"]
    assert canonical_decimal_text(fresh_1.exact_price, field_name="price") == sample_create_fields["price"]
    assert canonical_decimal_text(fresh_1.exact_cny_price, field_name="cny_price") == sample_create_fields["cny_price"]
    assert canonical_decimal_text(fresh_1.exact_market_value_cny, field_name="market_value_cny") == sample_create_fields["market_value_cny"]

    # 2. Update ONLY trailing 8th decimal digit of avg_cost: preview update_sample shows only avg_cost with exact value
    val2, norm2 = _build_val(exact_cost_2)
    prev_update = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val2,
        normalized_valuation=norm2,
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-f32-2"),
        persist=True,
        dry_run=True,
        overwrite_existing=True,
        run_id="run-f32-2",
    )
    sp_update = prev_update.details["snapshot_preview"]
    assert sp_update["to_update"] == 1
    assert sp_update["update_sample"][0]["record_id"] == fresh_1.record_id
    assert sp_update["update_sample"][0]["fields"] == {"avg_cost": "1.23456788"}

    auth2_real = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-19",
        run_id="run-f32-2",
        issuer="daily-nav-job",
        overwrite_existing=True,
        confirmed=True,
        target_digest=norm2.target_digest(as_of="2026-03-19"),
    )
    service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val2,
        normalized_valuation=norm2,
        snapshot_write_authority=auth2_real,
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-f32-2"),
        persist=True,
        dry_run=False,
        overwrite_existing=True,
        run_id="run-f32-2",
        nav_write_context=_ctx("run-f32-2"),
    )
    fresh_2 = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-03-19")[0]
    assert fresh_2.exact_avg_cost == exact_cost_2
    assert fresh_2.exact_quantity == exact_qty

    # 3. Clear avg_cost to None: preview update_sample explicitly shows {"avg_cost": None}
    val3, norm3 = _build_val(None)
    prev_clear = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val3,
        normalized_valuation=norm3,
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-f32-3"),
        persist=True,
        dry_run=True,
        overwrite_existing=True,
        run_id="run-f32-3",
    )
    sp_clear = prev_clear.details["snapshot_preview"]
    assert sp_clear["to_update"] == 1
    assert sp_clear["update_sample"][0]["fields"] == {"avg_cost": None}

    auth3_real = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-19",
        run_id="run-f32-3",
        issuer="daily-nav-job",
        overwrite_existing=True,
        confirmed=True,
        target_digest=norm3.target_digest(as_of="2026-03-19"),
    )
    service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val3,
        normalized_valuation=norm3,
        snapshot_write_authority=auth3_real,
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-f32-3"),
        persist=True,
        dry_run=False,
        overwrite_existing=True,
        run_id="run-f32-3",
        nav_write_context=_ctx("run-f32-3"),
    )
    fresh_3 = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-03-19")[0]
    assert fresh_3.avg_cost is None and fresh_3.exact_avg_cost is None


def test_finding_40_large_formal_nav_matches_atomic_snapshot_to_the_cent(tmp_path, monkeypatch):
    """Finding 40: Large formal NAV (10^14 + 0.01) persists exact Decimal total_value/stock_value matching snapshot."""
    from decimal import Decimal
    import sqlite3

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    storage = _make_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    manager = _make_manager(storage, tmp_path)
    service = NavRecordService(manager=manager, storage=storage)
    nav_date = date(2026, 3, 19)

    exact_qty = Decimal("100000000000.00001")
    expected_exact_total = Decimal("100000000000000.01")
    # Confirm float64 indeed rounds this boundary value to .02
    assert Decimal(str(float(expected_exact_total))) != expected_exact_total

    price_ev = {
        "AAPL": {
            "price": "1000",
            "cny_price": "1000",
            "currency": "CNY",
            "source": "test_provider",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
    }
    val, norm = _make_valuation(
        account="lx",
        holdings=[
            Holding(
                record_id="hld_aapl_huge",
                asset_id="AAPL",
                asset_name="Apple",
                asset_type=AssetType.US_STOCK,
                account="lx",
                broker="IBKR",
                quantity=exact_qty,
                avg_cost=Decimal("1000"),
                currency="CNY",
                asset_class=AssetClass.US_ASSET,
            )
        ],
        price_evidence=price_ev,
    )
    assert norm.total_value == expected_exact_total

    # 1. Dry-run preview preserves exact Decimal totals and matches snapshot preview
    seq_0 = storage.get_write_seq()
    dry_nav = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val,
        normalized_valuation=norm,
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-f40-dry"),
        persist=True,
        dry_run=True,
        overwrite_existing=False,
        run_id="run-f40-dry",
    )
    assert storage.get_write_seq() == seq_0
    assert dry_nav.exact_decimal("total_value") == expected_exact_total
    assert dry_nav.exact_decimal("stock_value") == expected_exact_total
    assert dry_nav.exact_decimal("shares") == expected_exact_total
    sp_fields = dry_nav.details["snapshot_preview"]["create_sample"][0]["fields"]
    assert sp_fields["market_value_cny"] == "100000000000000.01"
    nav_preview = storage.write_nav_record(dry_nav, overwrite_existing=False, dry_run=True)
    assert nav_preview["fields"]["total_value"] == "100000000000000.01"
    assert nav_preview["fields"]["stock_value"] == "100000000000000.01"
    assert nav_preview["fields"]["shares"] == "100000000000000.01"

    # 2. Official atomic commit persists exact 100000000000000.01 to BOTH nav_history and holdings_snapshot
    auth = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-19",
        run_id="run-f40-real",
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=norm.target_digest(as_of="2026-03-19"),
    )
    ctx = NavWriteContext(
        status="final",
        writer="daily-nav-job",
        write_reason="scheduled_close",
        nav_date=nav_date,
        run_id="run-f40-real",
    )
    committed = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val,
        normalized_valuation=norm,
        snapshot_write_authority=auth,
        cash_flow_dataset=_make_dataset(storage, "lx", nav_date, "run-f40-real"),
        persist=True,
        dry_run=False,
        overwrite_existing=False,
        run_id="run-f40-real",
        nav_write_context=ctx,
    )
    assert committed.exact_decimal("total_value") == expected_exact_total
    assert committed.exact_decimal("stock_value") == expected_exact_total

    conn = sqlite3.connect(tmp_path / "portfolio.sqlite3")
    try:
        nav_row = conn.execute(
            "SELECT total_value, stock_value, shares, cash_value FROM nav_history WHERE account = 'lx' AND date = '2026-03-19'"
        ).fetchone()
        snap_row = conn.execute(
            "SELECT market_value_cny FROM holdings_snapshot WHERE account = 'lx' AND as_of = '2026-03-19'"
        ).fetchone()
    finally:
        conn.close()
    assert nav_row == ("100000000000000.01", "100000000000000.01", "100000000000000.01", "0")
    assert snap_row == ("100000000000000.01",)

    readback = storage.get_nav_on_date("lx", nav_date)
    assert readback is not None
    assert readback.exact_decimal("total_value") == expected_exact_total
    assert readback.exact_decimal("stock_value") == expected_exact_total
    assert readback.exact_decimal("shares") == expected_exact_total


def test_finding_40_large_equity_plus_option_preview_commit_readback_and_mismatch_control(tmp_path, monkeypatch):
    """Finding 40 residual: Large equity (10^14 + 0.01) + 700 CNY option passes preview/commit/readback and rejects real 0.01 mismatches."""
    import copy
    from decimal import Decimal
    import sqlite3

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    storage = _make_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    manager = _make_manager(storage, tmp_path)
    service = NavRecordService(manager=manager, storage=storage)
    nav_date = date(2026, 3, 19)

    exact_equity = Decimal("100000000000000.01")
    exact_option = Decimal("700.00")
    expected_total = Decimal("100000000000700.01")
    # Confirm float64 rounds equity to .02 (the exact failure trigger)
    assert Decimal(str(float(exact_equity))) != exact_equity
    assert Decimal(str(float(expected_total))) != expected_total

    price_ev = {
        "AAPL": {
            "price": "1000",
            "cny_price": "1000",
            "currency": "CNY",
            "source": "test_provider",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
        "US.AAPL260619C200000": {
            "price": "1",
            "cny_price": "7",
            "currency": "USD",
            "source": "futu_opend_option_close",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
    }
    val, norm = _make_valuation(
        account="lx",
        holdings=[
            Holding(
                record_id="hld_aapl_huge",
                asset_id="AAPL",
                asset_name="Apple",
                asset_type=AssetType.US_STOCK,
                account="lx",
                broker="IBKR",
                quantity=Decimal("100000000000.00001"),
                avg_cost=Decimal("1000"),
                currency="CNY",
                asset_class=AssetClass.US_ASSET,
            ),
            Holding(
                record_id="hld_opt_1",
                asset_id="US.AAPL260619C200000",
                asset_name="AAPL Call",
                asset_type=AssetType.OPTION,
                contract_multiplier=100,
                account="lx",
                broker="IBKR",
                quantity=Decimal("1"),
                avg_cost=Decimal("1"),
                currency="USD",
                asset_class=AssetClass.US_ASSET,
            ),
        ],
        price_evidence=price_ev,
    )
    assert norm.equity_value == exact_equity
    assert norm.option_value == exact_option
    assert norm.non_cash_value == expected_total
    assert norm.total_value == expected_total

    run_id = "run-f40-mixed"
    auth = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-19",
        run_id=run_id,
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=norm.target_digest(as_of="2026-03-19"),
    )
    ctx = NavWriteContext(
        status="final",
        writer="daily-nav-job",
        write_reason="scheduled_close",
        nav_date=nav_date,
        run_id=run_id,
    )
    dataset = _make_dataset(storage, "lx", nav_date, run_id)

    # 1. Dry-run preview passes strict invariant check with exact Decimals & zero DB writes
    seq_0 = storage.get_write_seq()
    dry_nav = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val,
        normalized_valuation=norm,
        snapshot_write_authority=auth,
        cash_flow_dataset=dataset,
        persist=True,
        dry_run=True,
        overwrite_existing=False,
        run_id=run_id,
        nav_write_context=ctx,
    )
    assert storage.get_write_seq() == seq_0
    assert dry_nav.exact_decimal("total_value") == expected_total
    assert dry_nav.exact_decimal("stock_value") == expected_total
    assert dry_nav.exact_decimal("shares") == expected_total
    assert dry_nav.details["options"]["equity_value_cny_exact"] == "100000000000000.01"
    assert dry_nav.details["options"]["net_value_cny_exact"] == "700.00"
    assert isinstance(dry_nav.details["options"]["equity_value_cny"], float)
    assert isinstance(dry_nav.details["options"]["net_value_cny"], float)
    assert dry_nav.details["options"]["net_value_cny"] == 700.0
    preview_samples = dry_nav.details["snapshot_preview"]["create_sample"]
    assert len(preview_samples) == 2
    assert sum(Decimal(item["fields"]["market_value_cny"]) for item in preview_samples) == expected_total

    conn = sqlite3.connect(tmp_path / "portfolio.sqlite3")
    try:
        assert conn.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM holdings_snapshot").fetchone()[0] == 0
    finally:
        conn.close()

    # 2. Formal atomic commit persists both tables identically to the cent
    committed = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val,
        normalized_valuation=norm,
        snapshot_write_authority=auth,
        cash_flow_dataset=dataset,
        persist=True,
        dry_run=False,
        overwrite_existing=False,
        run_id=run_id,
        nav_write_context=ctx,
    )
    assert storage.get_write_seq() == seq_0 + 1
    assert committed.exact_decimal("total_value") == expected_total
    assert committed.exact_decimal("stock_value") == expected_total

    conn = sqlite3.connect(tmp_path / "portfolio.sqlite3")
    try:
        nav_row = conn.execute(
            "SELECT total_value, stock_value, shares, cash_value, fund_value "
            "FROM nav_history WHERE account = 'lx' AND date = '2026-03-19'"
        ).fetchone()
        snap_rows = conn.execute(
            "SELECT asset_id, market_value_cny FROM holdings_snapshot "
            "WHERE account = 'lx' AND as_of = '2026-03-19' ORDER BY asset_id"
        ).fetchall()
    finally:
        conn.close()

    assert nav_row == ("100000000000700.01", "100000000000700.01", "100000000000700.01", "0", "0")
    assert snap_rows == [
        ("AAPL", "100000000000000.01"),
        ("US.AAPL260619C200000", "700"),
    ]
    assert sum(Decimal(val_text) for _, val_text in snap_rows) == expected_total

    # 3. Readback from SQLite preserves exact Decimals and passes strict self-validation
    readback = storage.get_nav_on_date("lx", nav_date)
    assert readback is not None
    assert readback.exact_decimal("total_value") == expected_total
    assert readback.exact_decimal("stock_value") == expected_total
    assert readback.exact_decimal("shares") == expected_total
    assert readback.details["options"]["equity_value_cny_exact"] == "100000000000000.01"
    assert readback.details["options"]["net_value_cny_exact"] == "700.00"
    assert readback.details["options"]["net_value_cny"] == 700.0
    NavCalculator.assert_nav_invariants(
        nav_record=readback,
        cash_flow_dataset=dataset,
        require_finality=True,
    )

    # 4. Negative controls: strict 1-cent tolerance is NOT relaxed
    # 4a. Exact equity off by +0.01 (even with colliding float64) -> rejected
    bad_equity_exact = readback.model_copy(deep=True)
    bad_equity_exact.details = copy.deepcopy(readback.details)
    bad_equity_exact.details["options"]["equity_value_cny_exact"] = "100000000000000.02"
    with pytest.raises(ValueError, match="non-cash value disagrees with the option valuation breakdown"):
        NavCalculator.assert_nav_invariants(
            nav_record=bad_equity_exact,
            cash_flow_dataset=dataset,
            require_finality=True,
        )

    # 4b. Option value off by +0.01 -> rejected
    bad_option = readback.model_copy(deep=True)
    bad_option.details = copy.deepcopy(readback.details)
    bad_option.details["options"]["net_value_cny"] = 700.01
    bad_option.details["options"]["net_value_cny_exact"] = "700.01"
    with pytest.raises(ValueError, match="non-cash value disagrees with the option valuation breakdown"):
        NavCalculator.assert_nav_invariants(
            nav_record=bad_option,
            cash_flow_dataset=dataset,
            require_finality=True,
        )

    # 4c. Tampering compat float without updating *_exact -> rejected
    bad_compat = readback.model_copy(deep=True)
    bad_compat.details = copy.deepcopy(readback.details)
    bad_compat.details["options"]["equity_value_cny"] = 100000000000000.0
    with pytest.raises(ValueError, match="invalid option valuation breakdown"):
        NavCalculator.assert_nav_invariants(
            nav_record=bad_compat,
            cash_flow_dataset=dataset,
            require_finality=True,
        )

    # 4d. Sub-cent exact string -> rejected
    bad_subcent = readback.model_copy(deep=True)
    bad_subcent.details = copy.deepcopy(readback.details)
    bad_subcent.details["options"]["net_value_cny_exact"] = "700.001"
    with pytest.raises(ValueError, match="invalid option valuation breakdown"):
        NavCalculator.assert_nav_invariants(
            nav_record=bad_subcent,
            cash_flow_dataset=dataset,
            require_finality=True,
        )

    # 4e. Legacy options breakdown without *_exact keys remains readable and strictly checked
    legacy_ok = NAVHistory(
        date=nav_date,
        account="lx",
        total_value=1100.0,
        cash_value=100.0,
        stock_value=1000.0,
        fund_value=0.0,
        stock_weight=Decimal("1000") / Decimal("1100"),
        cash_weight=Decimal("100") / Decimal("1100"),
        shares=1100.0,
        nav=1.0,
        cash_flow=0.0,
        share_change=0.0,
        details={"options": {"net_value_cny": -20.0, "equity_value_cny": 1020.0}},
    )
    NavCalculator.assert_nav_invariants(nav_record=legacy_ok)
    legacy_bad = legacy_ok.model_copy(deep=True)
    legacy_bad.details = {"options": {"net_value_cny": -20.0, "equity_value_cny": 1020.01}}
    with pytest.raises(ValueError, match="non-cash value disagrees with the option valuation breakdown"):
        NavCalculator.assert_nav_invariants(nav_record=legacy_bad)


def test_finding_40_large_mixed_all_components_exact_decimal_breakdown(tmp_path, monkeypatch):
    """Finding 40: Large equity + option + fund + pending + cash keep exact Decimal breakdown across preview, commit, and readback."""
    import copy
    from decimal import Decimal
    import sqlite3
    from src.models import FUTU_PENDING_ASSET_ID

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    storage = _make_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    manager = _make_manager(storage, tmp_path)
    service = NavRecordService(manager=manager, storage=storage)
    nav_date = date(2026, 3, 19)

    exact_equity = Decimal("100000000000000.01")
    exact_option = Decimal("700.00")
    exact_fund = Decimal("100000000000000.01")
    exact_pending = Decimal("150.00")
    exact_cash = Decimal("50000.00")
    expected_non_cash = exact_equity + exact_option + exact_fund + exact_pending
    expected_total = expected_non_cash + exact_cash

    price_ev = {
        "AAPL": {
            "price": "1000",
            "cny_price": "1000",
            "currency": "CNY",
            "source": "test_provider",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
        "US.AAPL260619C200000": {
            "price": "1",
            "cny_price": "7",
            "currency": "USD",
            "source": "futu_opend_option_close",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
        "FUND001": {
            "price": "1000",
            "cny_price": "1000",
            "currency": "CNY",
            "source": "test_provider",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
        FUTU_PENDING_ASSET_ID: {
            "price": "1",
            "cny_price": "1",
            "currency": "CNY",
            "source": "fixed_identity",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
        "CNY-CASH": {
            "price": "1",
            "cny_price": "1",
            "currency": "CNY",
            "source": "fixed_identity",
            "fetched_at": "2026-03-19T08:30:00Z",
        },
    }
    val, norm = _make_valuation(
        account="lx",
        holdings=[
            Holding(
                record_id="hld_eq",
                asset_id="AAPL",
                asset_name="Apple",
                asset_type=AssetType.US_STOCK,
                account="lx",
                broker="IBKR",
                quantity=Decimal("100000000000.00001"),
                avg_cost=Decimal("1000"),
                currency="CNY",
                asset_class=AssetClass.US_ASSET,
            ),
            Holding(
                record_id="hld_opt",
                asset_id="US.AAPL260619C200000",
                asset_name="AAPL Call",
                asset_type=AssetType.OPTION,
                contract_multiplier=100,
                account="lx",
                broker="IBKR",
                quantity=Decimal("1"),
                avg_cost=Decimal("1"),
                currency="USD",
                asset_class=AssetClass.US_ASSET,
            ),
            Holding(
                record_id="hld_fund",
                asset_id="FUND001",
                asset_name="Test Fund",
                asset_type=AssetType.CN_FUND,
                account="lx",
                broker="IBKR",
                quantity=Decimal("100000000000.00001"),
                avg_cost=Decimal("1000"),
                currency="CNY",
                asset_class=AssetClass.CN_ASSET,
            ),
            Holding(
                record_id="hld_pending",
                asset_id=FUTU_PENDING_ASSET_ID,
                asset_name="Pending",
                asset_type=AssetType.OTHER,
                account="lx",
                broker="IBKR",
                quantity=Decimal("150"),
                avg_cost=Decimal("1"),
                currency="CNY",
                asset_class=AssetClass.CN_ASSET,
            ),
            Holding(
                record_id="hld_cash",
                asset_id="CNY-CASH",
                asset_name="CNY Cash",
                asset_type=AssetType.CASH,
                account="lx",
                broker="IBKR",
                quantity=Decimal("50000"),
                avg_cost=Decimal("1"),
                currency="CNY",
                asset_class=AssetClass.CASH,
            ),
        ],
        price_evidence=price_ev,
    )
    assert norm.non_cash_value == expected_non_cash
    assert norm.cash_value == exact_cash
    assert norm.total_value == expected_total

    run_id = "run-f40-all-components"
    auth = SnapshotWriteAuthority(
        account="lx",
        as_of="2026-03-19",
        run_id=run_id,
        issuer="daily-nav-job",
        overwrite_existing=False,
        confirmed=True,
        target_digest=norm.target_digest(as_of="2026-03-19"),
    )
    ctx = NavWriteContext(
        status="final",
        writer="daily-nav-job",
        write_reason="scheduled_close",
        nav_date=nav_date,
        run_id=run_id,
    )
    dataset = _make_dataset(storage, "lx", nav_date, run_id)

    dry_nav = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val,
        normalized_valuation=norm,
        snapshot_write_authority=auth,
        cash_flow_dataset=dataset,
        persist=True,
        dry_run=True,
        overwrite_existing=False,
        run_id=run_id,
        nav_write_context=ctx,
    )
    assert dry_nav.exact_decimal("total_value") == expected_total
    assert dry_nav.exact_decimal("stock_value") == expected_non_cash
    assert dry_nav.exact_decimal("cash_value") == exact_cash
    assert dry_nav.exact_decimal("fund_value") == exact_fund
    assert dry_nav.details["pending_asset_value_cny"] == 150.0
    assert dry_nav.details["pending_asset_value_cny_exact"] == "150.00"

    committed = service.record_nav(
        account="lx",
        nav_date=nav_date,
        valuation=val,
        normalized_valuation=norm,
        snapshot_write_authority=auth,
        cash_flow_dataset=dataset,
        persist=True,
        dry_run=False,
        overwrite_existing=False,
        run_id=run_id,
        nav_write_context=ctx,
    )
    assert committed.exact_decimal("total_value") == expected_total

    conn = sqlite3.connect(tmp_path / "portfolio.sqlite3")
    try:
        nav_row = conn.execute(
            "SELECT total_value, stock_value, cash_value, fund_value "
            "FROM nav_history WHERE account = 'lx' AND date = '2026-03-19'"
        ).fetchone()
        snap_values = [
            Decimal(row[0])
            for row in conn.execute(
                "SELECT market_value_cny FROM holdings_snapshot "
                "WHERE account = 'lx' AND as_of = '2026-03-19'"
            ).fetchall()
        ]
    finally:
        conn.close()
    assert nav_row == (
        "200000000050850.02",
        "200000000000850.02",
        "50000",
        "100000000000000.01",
    )
    assert len(snap_values) == 5
    assert sum(snap_values) == expected_total

    readback = storage.get_nav_on_date("lx", nav_date)
    assert readback is not None
    NavCalculator.assert_nav_invariants(
        nav_record=readback,
        cash_flow_dataset=dataset,
        require_finality=True,
    )

    bad_pending = readback.model_copy(deep=True)
    bad_pending.details = copy.deepcopy(readback.details)
    bad_pending.details["pending_asset_value_cny"] = 150.01
    bad_pending.details["pending_asset_value_cny_exact"] = "150.01"
    with pytest.raises(ValueError, match="non-cash value disagrees with the option valuation breakdown"):
        NavCalculator.assert_nav_invariants(
            nav_record=bad_pending,
            cash_flow_dataset=dataset,
            require_finality=True,
        )


def test_finding_45_batch_nav_upsert_preview_matches_actual_write_semantics(tmp_path, monkeypatch):
    """Finding 45: Batch write_nav_records dry-run preview matches upsert (omit None) vs replace (clear None)."""
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    storage = _make_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")

    seed_date = date(2026, 2, 9)
    storage.write_nav_record(
        NAVHistory(
            date=seed_date,
            account="lx",
            total_value=2000.0,
            cash_value=2000.0,
            stock_value=0.0,
            fund_value=0.0,
            shares=2000.0,
            nav=1.0,
            pnl=12.34,
            mtd_pnl=25.0,
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="test_seed",
                    nav_date=seed_date,
                ).to_details()
            },
        )
    )

    incoming = NAVHistory(
        date=seed_date,
        account="lx",
        total_value=2100.0,
        shares=2000.0,
        nav=1.05,
        details=None,
        pnl=None,
        mtd_pnl=None,
    )
    new_date = date(2026, 2, 10)
    incoming_new = NAVHistory(
        date=new_date,
        account="lx",
        total_value=2150.0,
        shares=2000.0,
        nav=1.075,
        details=None,
    )

    # 1. Upsert preview omits None columns on existing row, includes insert columns on new row
    up_preview = storage.write_nav_records([incoming, incoming_new], mode="upsert", dry_run=True)
    assert up_preview["dry_run"] is True
    by_date_up = {p["date"]: p for p in up_preview["previews"]}
    assert by_date_up["2026-02-09"]["existing"] is True
    assert "details_json" not in by_date_up["2026-02-09"]["fields"]
    assert "pnl" not in by_date_up["2026-02-09"]["fields"]
    assert "mtd_pnl" not in by_date_up["2026-02-09"]["fields"]
    assert by_date_up["2026-02-09"]["fields"]["total_value"] == "2100"
    assert by_date_up["2026-02-10"]["existing"] is False
    assert "details_json" in by_date_up["2026-02-10"]["fields"]
    assert by_date_up["2026-02-10"]["fields"]["details_json"] is None

    # Execute upsert -> preserves existing finality details and pnl/mtd_pnl
    up_res = storage.write_nav_records([incoming], mode="upsert", dry_run=False)
    assert up_res["updated"] == 1
    after_up = storage.get_nav_on_date("lx", seed_date)
    assert after_up is not None
    assert after_up.total_value == 2100.0
    assert after_up.details["finality"]["status"] == "final"
    assert after_up.pnl == 12.34
    assert after_up.mtd_pnl == 25.0

    # 2. Replace preview explicitly shows None columns being cleared to NULL
    rep_preview = storage.write_nav_records([incoming], mode="replace", dry_run=True)
    assert rep_preview["dry_run"] is True
    rep_fields = rep_preview["previews"][0]["fields"]
    assert rep_fields["details_json"] is None
    assert rep_fields["pnl"] is None
    assert rep_fields["mtd_pnl"] is None

    # Execute replace -> clears details_json and nullable stats to NULL
    rep_res = storage.write_nav_records([incoming], mode="replace", dry_run=False)
    assert rep_res["updated"] == 1
    after_rep = storage.get_nav_on_date("lx", seed_date)
    assert after_rep is not None
    assert after_rep.details is None
    assert after_rep.pnl is None
    assert after_rep.mtd_pnl is None
