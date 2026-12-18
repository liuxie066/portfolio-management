"""Tests for SQLite cold-start init, export-readonly, consistent-recovery backup/restore, and quiesce contention."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import multiprocessing
from pathlib import Path
import sqlite3
import stat

import pytest

from scripts import pm as pm_cli
from src import config
from src.app.cash_flow_effect_store import (
    CashFlowEffectStore,
    compute_effect_source_hash,
)
from src.app.compensation_service import CompensationService
from src.app.futu_sync_evidence import FutuSyncEvidenceStore, futu_holdings_digest
from src.app.operation_state_store import OperationStateStore
from src.domain.cash_flow_contracts import CompletedCashFlowFacts
from src.models import AssetType, Holding
from src.process_lock import (
    HostQuiesceTimeoutError,
    host_quiesce_exclusive,
    host_quiesce_shared,
)
from src.storage.sqlite import (
    BackupQuiesceError,
    RecoveryVerificationError,
    SqliteStorage,
    backup_consistent_recovery,
    export_readonly,
    init_sqlite_storage,
    restore_consistent_recovery,
    verify_schema_readonly,
)


def _seed_full_runtime_dir(data_dir: Path) -> dict:
    """Create a realistic 3-DB + evidence runtime directory with all 3 effect_kind enums and a deletion chain."""
    init_res = init_sqlite_storage(
        cutover_date="2026-01-01",
        data_dir=data_dir,
        confirm=True,
    )
    assert init_res["success"] is True

    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="富途",
            quantity=5000.0,
            currency="CNY",
        )
    )
    storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=2000.0,
            currency="CNY",
        )
    )

    # Active cash flow
    cf_active = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 1),
            account="lx",
            broker="IBKR",
            amount=Decimal("1000.00"),
            currency="CNY",
            source="manual",
        )
    )
    # Deleted cash flow (create then delete from primary table, keeping v1 applied + v2 deleted in effects store)
    cf_deleted = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 2),
            account="lx",
            broker="IBKR",
            amount=Decimal("500.00"),
            currency="CNY",
            source="manual",
        )
    )
    assert storage.delete_cash_flow_by_record_id(cf_deleted.record_id) is True

    effects = CashFlowEffectStore(data_dir / "cash_flow_effects.sqlite3")
    # 1. Active cash_flow effect
    active_src = {
        "record_id": cf_active.record_id,
        "account": "lx",
        "broker": "IBKR",
        "currency": "CNY",
        "signed_amount": "1000.00",
        "flow_date": "2026-02-01",
    }
    effects.create_version(
        source=active_src,
        source_hash=compute_effect_source_hash(active_src),
        state="applied",
        mode="apply",
        effect_kind="cash_flow",
    )

    # 2. Historical deletion chain: v1 applied -> v2 deleted=True with matching previous_source_hash
    v1_src = {
        "record_id": cf_deleted.record_id,
        "account": "lx",
        "broker": "IBKR",
        "currency": "CNY",
        "signed_amount": "500.00",
        "flow_date": "2026-02-02",
    }
    v1_hash = compute_effect_source_hash(v1_src)
    effects.create_version(
        source=v1_src,
        source_hash=v1_hash,
        state="applied",
        mode="apply",
        effect_kind="cash_flow",
    )
    v2_src = {
        "record_id": cf_deleted.record_id,
        "account": "lx",
        "broker": "IBKR",
        "currency": "CNY",
        "signed_amount": "0",
        "flow_date": "2026-02-02",
        "deleted": True,
        "previous_source_hash": v1_hash,
    }
    effects.create_version(
        source=v2_src,
        source_hash=compute_effect_source_hash(v2_src),
        state="record_only",
        mode="record_only",
        effect_kind="cash_flow",
    )

    # 3. cash_holding_external_change (synthetic ID holding:<asset_id>|<account>|<broker>)
    holding_src = {
        "record_id": "holding:CNY-CASH|lx|IBKR",
        "account": "lx",
        "broker": "IBKR",
        "currency": "CNY",
        "signed_amount": "0",
        "flow_date": "2026-02-03",
    }
    effects.create_version(
        source=holding_src,
        source_hash=compute_effect_source_hash(holding_src),
        state="record_only",
        mode="record_only",
        effect_kind="cash_holding_external_change",
    )

    # 4. broker_cash_reconciliation (synthetic ID futu-reconciliation:<asset_id>|<account>|<broker>)
    futu_src = {
        "record_id": "futu-reconciliation:CNY-CASH|lx|富途",
        "account": "lx",
        "broker": "富途",
        "currency": "CNY",
        "signed_amount": "0",
        "flow_date": "2026-02-03",
    }
    effects.create_version(
        source=futu_src,
        source_hash=compute_effect_source_hash(futu_src),
        state="record_only",
        mode="record_only",
        effect_kind="broker_cash_reconciliation",
    )

    # 5. Futu sync receipt matching live holdings_digest
    futu_store = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    digest = futu_holdings_digest(storage.get_holdings_fresh(account="lx"))
    futu_store.save(
        "lx",
        "sync-1",
        {"success": True, "account": "lx", "holdings_digest": digest,
         "holdings_digest_version": "pm.futu_holdings_digest.v3"},
    )

    # 6. Compensation log
    comp = CompensationService(storage=storage, queue_file=data_dir / "compensation_tasks.jsonl")
    comp.record(
        operation_type="TEST",
        account="lx",
        payload={"targets": []},
        error="none",
    )

    return {
        "storage": storage,
        "effects": effects,
        "cf_active": cf_active,
        "cf_deleted": cf_deleted,
    }


def test_init_export_readonly_and_consistent_recovery_backup_restore(tmp_path, monkeypatch):
    data_dir = tmp_path / "runtime"
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PM_STORAGE_BACKEND", "sqlite")
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)

    # Init preview creates zero files
    preview = init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=False)
    assert preview["dry_run"] is True
    assert not (data_dir / "portfolio.sqlite3").exists()

    seeded = _seed_full_runtime_dir(data_dir)
    for db_name in ("portfolio.sqlite3", "cash_flow_effects.sqlite3", "pm_operation_state.sqlite3"):
        assert stat.S_IMODE((data_dir / db_name).stat().st_mode) == 0o600

    # Export-readonly produces standalone verified DB + .sha256 sidecar and refuses overwrite
    export_file = tmp_path / "export.sqlite3"
    exp_res = export_readonly(out_path=export_file, db_path=data_dir / "portfolio.sqlite3")
    assert exp_res["success"] is True
    assert exp_res["integrity_check"] == "ok"
    assert exp_res["foreign_key_check"] == "ok"
    assert Path(exp_res["sha256_file"]).read_text(encoding="utf-8").startswith(exp_res["sha256"])
    with pytest.raises(FileExistsError):
        export_readonly(out_path=export_file, db_path=data_dir / "portfolio.sqlite3")

    # Online quiesce mode is explicitly rejected with ONLINE_QUIESCE_NOT_ENABLED and leaves no bundle
    online_dir = tmp_path / "backup_online"
    with pytest.raises(BackupQuiesceError) as exc_online:
        backup_consistent_recovery(out_dir=online_dir, data_dir=data_dir, quiesce_mode="online")
    assert exc_online.value.code == "ONLINE_QUIESCE_NOT_ENABLED"
    assert not online_dir.exists()

    # Maintenance consistent-recovery backup succeeds with all 3 effect kinds + deletion chain
    backup_dir = tmp_path / "backup_ok"
    backup_res = backup_consistent_recovery(
        out_dir=backup_dir,
        data_dir=data_dir,
        quiesce_mode="maintenance",
    )
    assert backup_res["success"] is True
    assert backup_res["verification"]["applying_count"] == 0
    assert backup_res["verification"]["deleted_cash_flow_chains"] == 1
    assert backup_res["verification"]["effect_chain_counts"] == {
        "broker_cash_reconciliation": 1,
        "cash_flow": 2,
        "cash_holding_external_change": 1,
    }
    assert backup_res["verification"]["futu_receipts_checked"] == ["lx"]
    assert (backup_dir / "manifest.json").is_file()

    # Restore verify-only writes nothing
    restore_target = tmp_path / "restored"
    verify_res = restore_consistent_recovery(
        from_dir=backup_dir,
        target_data_dir=restore_target,
        verify_only=True,
    )
    assert verify_res["success"] is True
    assert verify_res["applied"] is False
    assert not restore_target.exists()

    # Restore apply without confirm rejected
    with pytest.raises(ValueError, match="confirm=True"):
        restore_consistent_recovery(
            from_dir=backup_dir,
            target_data_dir=restore_target,
            verify_only=False,
            confirm=False,
        )

    # Restore apply into empty directory succeeds and clears quality artifact
    apply_res = restore_consistent_recovery(
        from_dir=backup_dir,
        target_data_dir=restore_target,
        verify_only=False,
        confirm=True,
    )
    assert apply_res["success"] is True
    assert apply_res["applied"] is True
    assert apply_res["next_step"] == "pm quality refresh"
    assert verify_schema_readonly(restore_target / "portfolio.sqlite3")["ok"] is True
    assert stat.S_IMODE((restore_target / "portfolio.sqlite3").stat().st_mode) == 0o600
    assert seeded["cf_active"].record_id in {
        r.record_id
        for r in SqliteStorage(
            db_path=restore_target / "portfolio.sqlite3",
            data_dir=restore_target,
        ).get_raw_cash_flows()
    }

    # Restoring into a non-empty target directory fails closed
    with pytest.raises(RecoveryVerificationError) as exc_nonempty:
        restore_consistent_recovery(
            from_dir=backup_dir,
            target_data_dir=restore_target,
            verify_only=True,
        )
    assert exc_nonempty.value.code == "TARGET_DIR_NOT_EMPTY"


def test_backup_and_restore_fail_closed_on_corrupted_chains_tampering_and_mmf(tmp_path, monkeypatch):
    data_dir = tmp_path / "runtime"
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    mmf_dir = tmp_path / "mmf_shared"
    mmf_dir.mkdir()
    (mmf_dir / "lx.json").write_text('{"schema":"futu.mmf-funding.v1","account":"lx","status":"none","transfers":[],"adjustments":{}}', encoding="utf-8")
    monkeypatch.setenv("FUTU_MMF_FUNDING_DIR", str(mmf_dir))

    _seed_full_runtime_dir(data_dir)

    # Baseline backup with external MMF succeeds
    backup_dir = tmp_path / "backup_mmf"
    res = backup_consistent_recovery(out_dir=backup_dir, data_dir=data_dir)
    assert res["success"] is True

    # 1. Tampering with external MMF file fails restore closed
    (mmf_dir / "lx.json").write_text('{"tampered":true}', encoding="utf-8")
    with pytest.raises(RecoveryVerificationError) as exc_mmf:
        restore_consistent_recovery(
            from_dir=backup_dir,
            target_data_dir=tmp_path / "dest_mmf",
            verify_only=True,
        )
    assert exc_mmf.value.code == "MMF_SHARED_MISMATCH"
    # Restore MMF file
    (mmf_dir / "lx.json").write_text('{"schema":"futu.mmf-funding.v1","account":"lx","status":"none","transfers":[],"adjustments":{}}', encoding="utf-8")

    # 2. Tampering with a file inside backup bundle fails restore closed
    comp_copy = backup_dir / "compensation_tasks.jsonl"
    original_comp = comp_copy.read_bytes()
    comp_copy.write_bytes(original_comp + b'{"tampered":1}\n')
    with pytest.raises(RecoveryVerificationError) as exc_tamper:
        restore_consistent_recovery(
            from_dir=backup_dir,
            target_data_dir=tmp_path / "dest_tamper",
            verify_only=True,
        )
    assert exc_tamper.value.code == "MANIFEST_TAMPERED"
    comp_copy.write_bytes(original_comp)

    # 3. Missing artifact fails restore closed
    comp_copy.unlink()
    with pytest.raises(RecoveryVerificationError) as exc_missing:
        restore_consistent_recovery(
            from_dir=backup_dir,
            target_data_dir=tmp_path / "dest_missing",
            verify_only=True,
        )
    assert exc_missing.value.code == "MISSING_RECOVERY_ARTIFACT"
    comp_copy.write_bytes(original_comp)

    # 4. Extra undeclared file fails restore closed
    extra_file = backup_dir / "injected.txt"
    extra_file.write_text("surprise", encoding="utf-8")
    with pytest.raises(RecoveryVerificationError) as exc_extra:
        restore_consistent_recovery(
            from_dir=backup_dir,
            target_data_dir=tmp_path / "dest_extra",
            verify_only=True,
        )
    assert exc_extra.value.code == "MANIFEST_TAMPERED"
    extra_file.unlink()

    # 5. Broken deletion chain (forged previous_source_hash) fails backup closed
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    effects_db = data_dir / "cash_flow_effects.sqlite3"
    conn = sqlite3.connect(effects_db)
    try:
        row = conn.execute(
            "SELECT effect_id, source_json FROM cash_flow_effects WHERE effect_kind = 'cash_flow' AND version = 2"
        ).fetchone()
        forged = json.loads(row[1])
        forged["previous_source_hash"] = "0" * 64
        conn.execute(
            "UPDATE cash_flow_effects SET source_json = ? WHERE effect_id = ?",
            (json.dumps(forged), row[0]),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(RecoveryVerificationError) as exc_chain:
        backup_consistent_recovery(out_dir=tmp_path / "backup_bad_chain", data_dir=data_dir)
    assert exc_chain.value.code == "EFFECT_VERSION_CHAIN_BROKEN"
    assert not (tmp_path / "backup_bad_chain").exists()

    # 6. Unknown effect_kind fails backup closed
    data_dir2 = tmp_path / "runtime_unknown_kind"
    _seed_full_runtime_dir(data_dir2)
    conn = sqlite3.connect(data_dir2 / "cash_flow_effects.sqlite3")
    try:
        conn.execute(
            "UPDATE cash_flow_effects SET effect_kind = 'mystery_kind' WHERE effect_kind = 'broker_cash_reconciliation'"
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(RecoveryVerificationError) as exc_kind:
        backup_consistent_recovery(out_dir=tmp_path / "backup_bad_kind", data_dir=data_dir2)
    assert exc_kind.value.code == "UNKNOWN_EFFECT_KIND"

    # 7. Applying state present fails backup closed
    data_dir3 = tmp_path / "runtime_applying"
    _seed_full_runtime_dir(data_dir3)
    conn = sqlite3.connect(data_dir3 / "cash_flow_effects.sqlite3")
    try:
        conn.execute("UPDATE cash_flow_effects SET state = 'applying' WHERE effect_kind = 'broker_cash_reconciliation'")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(RecoveryVerificationError) as exc_apply:
        backup_consistent_recovery(out_dir=tmp_path / "backup_applying", data_dir=data_dir3)
    assert exc_apply.value.code == "APPLYING_EFFECT_PRESENT"

    # 8. Futu receipt digest mismatch fails backup closed
    data_dir4 = tmp_path / "runtime_futu_bad"
    _seed_full_runtime_dir(data_dir4)
    latest_path = data_dir4 / "futu_sync_receipts" / "lx" / "latest.json"
    receipt = json.loads(latest_path.read_text(encoding="utf-8"))
    receipt["holdings_digest"] = "f" * 64
    latest_path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(RecoveryVerificationError) as exc_futu:
        backup_consistent_recovery(out_dir=tmp_path / "backup_futu_bad", data_dir=data_dir4)
    assert exc_futu.value.code == "FUTU_RECEIPT_DIGEST_MISMATCH"


def _hold_direct_writer_process(data_dir_str: str, acquired_evt, release_evt):
    """Pause inside real OperationReceiptOutboxService.dispatch_pending without manual outer lock."""
    import os

    os.environ["PM_DATA_DIR"] = data_dir_str
    os.environ["PM_FEISHU_NOTIFICATIONS_ENABLED"] = "true"
    from src.app.operation_receipt_outbox_service import OperationReceiptOutboxService

    data_dir = Path(data_dir_str)
    op_store = OperationStateStore(
        data_dir / "pm_operation_state.sqlite3",
        data_dir=data_dir,
    )
    op_store.enqueue_operation_receipt(
        receipt_key="op_dispatch_hold_1",
        receipt_type="holding_case_closed",
        payload={"case_key": "case-hold-1"},
    )

    def paused_renderer(payload):
        acquired_evt.set()
        release_evt.wait(timeout=10)
        return {"success": True, "delivery_state": "accepted", "message_id": "msg_hold_1"}

    svc = OperationReceiptOutboxService(
        store=op_store,
        renderers={"holding_case_closed": paused_renderer},
    )
    res = svc.dispatch_pending(limit=10)
    assert res["sent"] == 1


def _run_backup_process(data_dir_str: str, out_dir_str: str, timeout: float, queue):
    try:
        res = backup_consistent_recovery(
            out_dir=Path(out_dir_str),
            data_dir=Path(data_dir_str),
            quiesce_mode="maintenance",
            timeout=timeout,
        )
        queue.put(("ok", res["out_dir"]))
    except Exception as exc:
        queue.put(("err", getattr(exc, "code", type(exc).__name__), str(exc)))


def _attempt_inbox_accept_process(data_dir_str: str, queue):
    import os
    import time

    os.environ["PM_DATA_DIR"] = data_dir_str
    start = time.monotonic()
    data_dir = Path(data_dir_str)
    store = OperationStateStore(
        data_dir / "pm_operation_state.sqlite3",
        read_only=True,
        data_dir=data_dir,
    )
    try:
        with store._connect_inbox_accept():
            queue.put(("acquired", time.monotonic() - start))
    except Exception as exc:
        queue.put(("err", getattr(exc, "code", type(exc).__name__), time.monotonic() - start))


def test_multiprocess_direct_writer_contends_with_backup_timeout_and_wait(tmp_path):
    data_dir = tmp_path / "mp_runtime"
    _seed_full_runtime_dir(data_dir)
    ctx = multiprocessing.get_context("spawn")

    # Case 1: Writer holds LOCK_SH longer than backup timeout -> timeout with NO backup directory
    acquired = ctx.Event()
    release = ctx.Event()
    writer = ctx.Process(
        target=_hold_direct_writer_process,
        args=(str(data_dir), acquired, release),
    )
    writer.start()
    try:
        assert acquired.wait(timeout=5)
        timeout_out = tmp_path / "backup_timeout"
        with pytest.raises(HostQuiesceTimeoutError) as exc_timeout:
            backup_consistent_recovery(
                out_dir=timeout_out,
                data_dir=data_dir,
                quiesce_mode="maintenance",
                timeout=0.25,
            )
        assert exc_timeout.value.code == "HOST_QUIESCE_TIMEOUT"
        assert not timeout_out.exists()

        # Case 2: Backup waits for writer to release LOCK_SH, then produces valid recovery set
        wait_out = tmp_path / "backup_after_wait"
        q = ctx.Queue()
        backup_proc = ctx.Process(
            target=_run_backup_process,
            args=(str(data_dir), str(wait_out), 5.0, q),
        )
        backup_proc.start()
        # Still running while writer holds LOCK_SH
        assert backup_proc.is_alive()
        release.set()
        outcome = q.get(timeout=8)
        backup_proc.join(timeout=5)
        assert outcome[0] == "ok"
        assert (wait_out / "manifest.json").is_file()
        # Finding 04: backup captured after dispatch_pending released LOCK_SH sees terminal 'sent', never 'sending'
        op_bak_conn = sqlite3.connect(wait_out / "pm_operation_state.sqlite3")
        try:
            row = op_bak_conn.execute(
                "SELECT status, message_id FROM operation_receipt_outbox WHERE receipt_key = 'op_dispatch_hold_1'"
            ).fetchone()
            assert row == ("sent", "msg_hold_1")
        finally:
            op_bak_conn.close()
    finally:
        release.set()
        writer.join(timeout=5)
        assert writer.exitcode == 0

    # Case 3: _connect_inbox_accept respects bounded 1s timeout under LOCK_EX (never 10s!)
    q2 = ctx.Queue()
    with host_quiesce_exclusive(data_dir=data_dir, timeout=5.0):
        inbox_proc = ctx.Process(target=_attempt_inbox_accept_process, args=(str(data_dir), q2))
        inbox_proc.start()
        outcome2 = q2.get(timeout=5)
        inbox_proc.join(timeout=5)
    assert outcome2[0] == "err"
    assert outcome2[1] == "HOST_QUIESCE_TIMEOUT"
    assert outcome2[2] < 3.0


def test_pm_cli_storage_subcommands_end_to_end(tmp_path, monkeypatch, capsys):
    data_dir = tmp_path / "cli_data"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"data:\n  dir: {data_dir}\nstorage:\n  backend: sqlite\ncash_flow:\n  effects:\n    cutover_date: '2026-01-01'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("PM_DATA_DIR", raising=False)
    monkeypatch.delenv("PM_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", raising=False)
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    monkeypatch.setattr(config, "_cached_config", None)

    # 1. pm storage init --backend sqlite --cutover-date 2026-01-01 --confirm --json
    rc = pm_cli.main([
        "storage", "init",
        "--backend", "sqlite",
        "--cutover-date", "2026-01-01",
        "--confirm", "--json",
    ])
    assert rc == 0
    out_init = json.loads(capsys.readouterr().out)
    assert out_init["success"] is True
    assert out_init["portfolio_write_seq"] == 0

    # 2. pm storage export-readonly
    export_path = tmp_path / "cli_export.sqlite3"
    rc = pm_cli.main(["storage", "export-readonly", "--out", str(export_path), "--json"])
    assert rc == 0
    out_exp = json.loads(capsys.readouterr().out)
    assert out_exp["success"] is True
    assert export_path.is_file()

    # 3. pm storage backup --quiesce-mode online rejected
    rc = pm_cli.main([
        "storage", "backup",
        "--mode", "consistent-recovery",
        "--out", str(tmp_path / "cli_backup_online"),
        "--quiesce-mode", "online",
        "--json",
    ])
    assert rc == 1
    out_online = json.loads(capsys.readouterr().out)
    assert out_online["success"] is False
    assert out_online["code"] == "ONLINE_QUIESCE_NOT_ENABLED"

    # 4. pm storage backup --quiesce-mode maintenance succeeds
    backup_dir = tmp_path / "cli_backup"
    rc = pm_cli.main([
        "storage", "backup",
        "--mode", "consistent-recovery",
        "--out", str(backup_dir),
        "--quiesce-mode", "maintenance",
        "--json",
    ])
    assert rc == 0
    out_bak = json.loads(capsys.readouterr().out)
    assert out_bak["success"] is True

    # 5. pm storage restore --apply --confirm
    restore_dir = tmp_path / "cli_restored"
    rc = pm_cli.main([
        "storage", "restore",
        "--from", str(backup_dir),
        "--target-data-dir", str(restore_dir),
        "--apply", "--confirm", "--json",
    ])
    assert rc == 0
    out_res = json.loads(capsys.readouterr().out)
    assert out_res["success"] is True
    assert out_res["applied"] is True


def _external_db_writer_process(
    data_dir_str: str,
    ext_portfolio_str: str,
    ext_effects_str: str,
    started_evt,
    done_queue,
):
    """Attempt writes to external PM_SQLITE_DB_PATH and external effects DB while parent holds EX."""
    import os
    import time

    os.environ["PM_DATA_DIR"] = data_dir_str
    os.environ["PM_STORAGE_BACKEND"] = "sqlite"
    os.environ["PM_SQLITE_DB_PATH"] = ext_portfolio_str
    from src import config as cfg
    from src.app.cash_flow_effect_store import (
        CashFlowEffectStore,
        compute_effect_source_hash,
    )
    from src.storage.factory import create_storage

    cfg._cached_config = None
    started_evt.set()
    t0 = time.monotonic()
    storage = create_storage()
    storage.accounts.create_account(account_id="ext_acc", display_name="External")
    t_portfolio = time.monotonic() - t0

    eff_store = CashFlowEffectStore(db_path=ext_effects_str)
    src = {
        "record_id": "cf_ext_1",
        "account": "ext_acc",
        "broker": "IBKR",
        "currency": "CNY",
        "signed_amount": "10.00",
        "flow_date": "2026-05-01",
    }
    eff_store.create_version(
        source=src,
        source_hash=compute_effect_source_hash(src),
        state="pending",
        mode="apply_delta",
    )
    t_total = time.monotonic() - t0
    done_queue.put({"t_portfolio": t_portfolio, "t_total": t_total, "write_seq": storage.get_write_seq()})


def test_finding_02_external_db_paths_share_pm_data_dir_quiesce_barrier(tmp_path):
    """Finding 02: writers targeting external portfolio/effects DB paths wait while PM_DATA_DIR holds EX."""
    import time

    data_dir = tmp_path / "pm_data"
    ext_dir = tmp_path / "external_dbs"
    ext_dir.mkdir(parents=True)
    ext_portfolio = ext_dir / "portfolio.sqlite3"
    ext_effects = ext_dir / "cash_flow_effects.sqlite3"
    ext_operation = data_dir / "pm_operation_state.sqlite3"

    init_sqlite_storage(
        cutover_date="2026-01-01",
        data_dir=data_dir,
        db_path=ext_portfolio,
        effects_db_path=ext_effects,
        operation_db_path=ext_operation,
        confirm=True,
    )

    ctx = multiprocessing.get_context("spawn")
    started = ctx.Event()
    done_q = ctx.Queue()
    with host_quiesce_exclusive(data_dir=data_dir, timeout=5.0):
        proc = ctx.Process(
            target=_external_db_writer_process,
            args=(str(data_dir), str(ext_portfolio), str(ext_effects), started, done_q),
        )
        proc.start()
        assert started.wait(timeout=5)
        time.sleep(0.35)
        # Child MUST still be blocked waiting on data_dir/locks/host-quiesce.lock
        assert proc.is_alive()
        assert done_q.empty()
    # Once parent releases EX, child completes both external DB writes
    result = done_q.get(timeout=8)
    proc.join(timeout=5)
    assert proc.exitcode == 0
    assert result["t_portfolio"] >= 0.25
    assert result["write_seq"] == 1
    assert not (ext_dir / "locks" / "host-quiesce.lock").exists()


def test_finding_09_missing_workflow_tables_unique_index_or_write_seq_rejected(tmp_path):
    """Finding 09: dropping workflow tables, critical unique index, or write_seq fails verification."""
    from src.storage.sqlite.migrations import apply_migrations, verify_schema_readonly
    from src.storage.sqlite.connection import SqliteConnectionManager

    # 1. Drop each required workflow table from pm_operation_state.sqlite3
    for table_to_drop in (
        "cash_flow_fx_confirmations",
        "futu_mmf_transfer_observations",
        "futu_refresh_inbox",
    ):
        d = tmp_path / f"drop_op_{table_to_drop}"
        _seed_full_runtime_dir(d)
        conn = sqlite3.connect(d / "pm_operation_state.sqlite3")
        conn.execute(f"DROP TABLE {table_to_drop}")
        conn.commit()
        conn.close()
        with pytest.raises(RecoveryVerificationError) as exc_info:
            backup_consistent_recovery(out_dir=tmp_path / f"bak_op_{table_to_drop}", data_dir=d)
        assert exc_info.value.code == "INTEGRITY_CHECK_FAILED"

    # 2. Drop cash_flow_fx_confirmations from cash_flow_effects.sqlite3
    d_eff = tmp_path / "drop_eff_fx"
    _seed_full_runtime_dir(d_eff)
    conn = sqlite3.connect(d_eff / "cash_flow_effects.sqlite3")
    conn.execute("DROP TABLE cash_flow_fx_confirmations")
    conn.commit()
    conn.close()
    with pytest.raises(RecoveryVerificationError) as exc_eff:
        backup_consistent_recovery(out_dir=tmp_path / "bak_eff_fx", data_dir=d_eff)
    assert exc_eff.value.code == "INTEGRITY_CHECK_FAILED"

    # 3. Drop critical unique index idx_effect_apply_receipts_futu_posting from portfolio.sqlite3
    d_idx = tmp_path / "drop_idx"
    _seed_full_runtime_dir(d_idx)
    conn = sqlite3.connect(d_idx / "portfolio.sqlite3")
    conn.execute("DROP INDEX idx_effect_apply_receipts_futu_posting")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="missing required indexes"):
        verify_schema_readonly(d_idx / "portfolio.sqlite3")
    with pytest.raises(RecoveryVerificationError) as exc_idx:
        backup_consistent_recovery(out_dir=tmp_path / "bak_idx", data_dir=d_idx)
    assert exc_idx.value.code == "INTEGRITY_CHECK_FAILED"

    # 4. Delete write_seq from db_meta -> verify_schema_readonly, apply_migrations, and backup ALL reject!
    d_seq = tmp_path / "drop_seq"
    _seed_full_runtime_dir(d_seq)
    conn = sqlite3.connect(d_seq / "portfolio.sqlite3")
    conn.execute("DELETE FROM db_meta WHERE key = 'write_seq'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="write_seq"):
        verify_schema_readonly(d_seq / "portfolio.sqlite3")
    with pytest.raises(RuntimeError, match="write_seq"):
        apply_migrations(SqliteConnectionManager(d_seq / "portfolio.sqlite3", data_dir=d_seq))
    with pytest.raises(RecoveryVerificationError) as exc_seq:
        backup_consistent_recovery(out_dir=tmp_path / "bak_seq", data_dir=d_seq)
    assert exc_seq.value.code == "INTEGRITY_CHECK_FAILED"


def test_finding_10_missing_nav_valuation_ref_and_missing_futu_digest_rejected(tmp_path):
    """Finding 10: missing NAV-referenced evidence file and success=true receipt lacking digest are rejected."""
    from src.app.nav_valuation_evidence_service import NavValuationEvidenceStore
    from src.models import NAVHistory

    # 1. NAV references a valuation_ref whose evidence file is absent
    d1 = tmp_path / "missing_nav_ev"
    _seed_full_runtime_dir(d1)
    storage = SqliteStorage(db_path=d1 / "portfolio.sqlite3", data_dir=d1)
    missing_ref = NavValuationEvidenceStore._reference(
        account="lx",
        nav_date="2026-05-15",
        digest="a" * 64,
    )
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 5, 15),
            account="lx",
            total_value=1000.0,
            cash_value=1000.0,
            stock_value=0.0,
            shares=1000.0,
            nav=1.0,
            details={"finality": {"provenance": {"valuation_ref": missing_ref}}},
        ),
        overwrite_existing=False,
    )
    with pytest.raises(RecoveryVerificationError) as exc_nav_ev:
        backup_consistent_recovery(out_dir=tmp_path / "bak_missing_nav_ev", data_dir=d1)
    assert exc_nav_ev.value.code == "MISSING_RECOVERY_ARTIFACT"

    # 2. futu_sync_receipts/lx/latest.json has success=true but no holdings_digest
    d2 = tmp_path / "missing_futu_digest"
    _seed_full_runtime_dir(d2)
    latest_path = d2 / "futu_sync_receipts" / "lx" / "latest.json"
    receipt = json.loads(latest_path.read_text(encoding="utf-8"))
    receipt.pop("holdings_digest", None)
    receipt["success"] = True
    latest_path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(RecoveryVerificationError) as exc_futu:
        backup_consistent_recovery(out_dir=tmp_path / "bak_missing_futu_digest", data_dir=d2)
    assert exc_futu.value.code == "FUTU_RECEIPT_DIGEST_MISMATCH"


def test_finding_11_manifest_omitted_mmf_or_altered_identity_rejected(tmp_path, monkeypatch):
    """Finding 11: deleting external_mmf_funding or tampering identity/cutover/mode/hash fails restore."""
    data_dir = tmp_path / "src_mmf_strict"
    _seed_full_runtime_dir(data_dir)
    mmf_dir = tmp_path / "mmf_shared"
    mmf_dir.mkdir()
    (mmf_dir / "funding.json").write_text('{"ok": true}', encoding="utf-8")
    monkeypatch.setenv("FUTU_MMF_FUNDING_DIR", str(mmf_dir))

    backup_dir = tmp_path / "bak_mmf_strict"
    bak = backup_consistent_recovery(out_dir=backup_dir, data_dir=data_dir)
    manifest_path = backup_dir / "manifest.json"
    original_manifest_text = manifest_path.read_text(encoding="utf-8")

    # Unset FUTU_MMF_FUNDING_DIR: original bundle must fail with MMF_SHARED_MISMATCH
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    with pytest.raises(RecoveryVerificationError) as exc_mmf:
        restore_consistent_recovery(
            from_dir=backup_dir,
            target_data_dir=tmp_path / "r_mmf_missing",
            verify_only=True,
        )
    assert exc_mmf.value.code == "MMF_SHARED_MISMATCH"

    # Deleting external_mmf_funding from manifest.json MUST fail with MANIFEST_TAMPERED (never bypass!)
    tampered = json.loads(original_manifest_text)
    tampered.pop("external_mmf_funding")
    manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(RecoveryVerificationError) as exc_del:
        restore_consistent_recovery(
            from_dir=backup_dir,
            target_data_dir=tmp_path / "r_mmf_deleted",
            verify_only=True,
        )
    assert exc_del.value.code == "MANIFEST_TAMPERED"

    # Restore valid env & check tampering mode, portfolio_database_id, effects_cutover_date
    monkeypatch.setenv("FUTU_MMF_FUNDING_DIR", str(mmf_dir))
    for field, bad_val in (
        ("mode", "export-readonly"),
        ("portfolio_database_id", "forged-db-id"),
        ("effects_cutover_date", "2099-12-31"),
        ("effects_database_id", "forged-eff-id"),
    ):
        altered = json.loads(original_manifest_text)
        altered[field] = bad_val
        manifest_path.write_text(json.dumps(altered), encoding="utf-8")
        with pytest.raises(RecoveryVerificationError) as exc_alt:
            restore_consistent_recovery(
                from_dir=backup_dir,
                target_data_dir=tmp_path / f"r_alt_{field}",
                verify_only=True,
            )
        assert exc_alt.value.code == "MANIFEST_TAMPERED"

    # Restore original manifest and test expected_manifest_sha256 verification
    manifest_path.write_text(original_manifest_text, encoding="utf-8")
    with pytest.raises(RecoveryVerificationError) as exc_hash:
        restore_consistent_recovery(
            from_dir=backup_dir,
            target_data_dir=tmp_path / "r_bad_sha",
            verify_only=True,
            expected_manifest_sha256="0" * 64,
        )
    assert exc_hash.value.code == "MANIFEST_TAMPERED"

    ok = restore_consistent_recovery(
        from_dir=backup_dir,
        target_data_dir=tmp_path / "r_good_sha",
        verify_only=True,
        expected_manifest_sha256=bak["manifest_sha256"],
    )
    assert ok["success"] is True


def test_finding_12_no_silent_db_creation_and_init_rejects_mixed_or_nonempty_dbs(tmp_path, monkeypatch):
    """Finding 12: create_storage refuses missing DB; init rejects mixed 1/2/3 DBs and non-empty DBs."""
    from src.storage.factory import create_storage

    # 1. Empty dir: create_storage refuses and creates NO file
    empty_dir = tmp_path / "empty_init"
    empty_dir.mkdir()
    monkeypatch.setenv("PM_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("PM_DATA_DIR", str(empty_dir))
    monkeypatch.delenv("PM_SQLITE_DB_PATH", raising=False)
    monkeypatch.setattr(config, "_cached_config", None)
    with pytest.raises(RuntimeError, match="not initialized"):
        create_storage()
    assert not (empty_dir / "portfolio.sqlite3").exists()

    # 2. Fresh init succeeds with write_seq == 0; legal idempotent retry on empty DBs succeeds
    res1 = init_sqlite_storage(cutover_date="2026-01-01", data_dir=empty_dir, confirm=True)
    assert res1["success"] is True
    assert res1["portfolio_write_seq"] == 0
    res_retry = init_sqlite_storage(cutover_date="2026-01-01", data_dir=empty_dir, confirm=True)
    assert res_retry["success"] is True
    assert res_retry["portfolio_write_seq"] == 0

    # Retry with different cutover_date rejected
    with pytest.raises(RecoveryVerificationError) as exc_cut:
        init_sqlite_storage(cutover_date="2026-02-01", data_dir=empty_dir, confirm=True)
    assert exc_cut.value.code == "STORAGE_ALREADY_INITIALIZED"

    # 3. Non-empty portfolio DB (after writing an account) cannot be re-initialized
    storage = create_storage()
    storage.accounts.create_account(account_id="lx", display_name="LX")
    assert storage.get_write_seq() == 1
    with pytest.raises(RecoveryVerificationError) as exc_nonempty:
        init_sqlite_storage(cutover_date="2026-01-01", data_dir=empty_dir, confirm=True)
    assert exc_nonempty.value.code == "STORAGE_ALREADY_INITIALIZED"

    # 4. Missing 1 of 3 DBs (missing portfolio.sqlite3 while workflow DBs exist) -> MIXED_STORAGE_STATE
    mixed_dir = tmp_path / "mixed_missing_portfolio"
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=mixed_dir, confirm=True)
    (mixed_dir / "portfolio.sqlite3").unlink()
    with pytest.raises(RecoveryVerificationError) as exc_mix1:
        init_sqlite_storage(cutover_date="2026-01-01", data_dir=mixed_dir, confirm=True)
    assert exc_mix1.value.code == "MIXED_STORAGE_STATE"
    assert not (mixed_dir / "portfolio.sqlite3").exists()

    # 5. Only portfolio.sqlite3 exists (workflow DBs missing) -> MIXED_STORAGE_STATE
    mixed_dir2 = tmp_path / "mixed_only_portfolio"
    mixed_dir2.mkdir()
    SqliteStorage(db_path=mixed_dir2 / "portfolio.sqlite3", data_dir=mixed_dir2, auto_initialize=True)
    with pytest.raises(RecoveryVerificationError) as exc_mix2:
        init_sqlite_storage(cutover_date="2026-01-01", data_dir=mixed_dir2, confirm=True)
    assert exc_mix2.value.code == "MIXED_STORAGE_STATE"


def test_finding_21_and_22_nonfinite_timeout_rejected_and_readme_synced(tmp_path, monkeypatch):
    """Findings 21 & 22: nan/inf/negative timeouts rejected at barrier & CLI; README reflects PR-2."""
    from scripts import pm as pm_cli

    # Barrier rejects nan, inf, -inf, negative, bool; preserves explicit None internally
    for bad_timeout in (float("nan"), float("inf"), float("-inf"), -0.1, True):
        with pytest.raises(ValueError, match="finite non-negative"):
            with host_quiesce_exclusive(data_dir=tmp_path, timeout=bad_timeout):
                pass
        with pytest.raises(ValueError, match="finite non-negative"):
            backup_consistent_recovery(out_dir=tmp_path / "b_bad", data_dir=tmp_path, timeout=bad_timeout)

    with host_quiesce_shared(data_dir=tmp_path, timeout=None):
        pass

    # CLI rejects --timeout nan and --timeout inf immediately
    for bad_arg in ("nan", "inf", "-1"):
        with pytest.raises(SystemExit) as exc_cli:
            pm_cli.main([
                "storage", "backup",
                "--mode", "consistent-recovery",
                "--out", str(tmp_path / f"cli_bad_{bad_arg}"),
                "--timeout", bad_arg,
            ])
        assert exc_cli.value.code != 0

    # Finding 22: README reflects PR-2 SQLite cold-start, maintenance backup, and online rejection
    readme_text = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert "STORAGE_BACKEND_NOT_IMPLEMENTED" not in readme_text
    assert "pm storage init --backend sqlite" in readme_text
    assert "ONLINE_QUIESCE_NOT_ENABLED" in readme_text
    assert "host-quiesce.lock" in readme_text


def test_finding_09_weakened_partial_index_and_renamed_workflow_column_rejected(tmp_path, monkeypatch):
    """Finding 09: weakened partial unique index WHERE clause & missing/renamed workflow DB columns fail closed."""
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    monkeypatch.delenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", raising=False)

    # Sample 1: Weaken idx_effect_apply_receipts_futu_posting predicate by appending AND effect_version = 1
    d1 = tmp_path / "weak_idx_data"
    _seed_full_runtime_dir(d1)
    conn1 = sqlite3.connect(d1 / "portfolio.sqlite3")
    try:
        conn1.execute("DROP INDEX idx_effect_apply_receipts_futu_posting")
        conn1.execute(
            """
            CREATE UNIQUE INDEX idx_effect_apply_receipts_futu_posting
            ON effect_apply_receipts(futu_posting_account, futu_posting_reference)
            WHERE futu_posting_reference IS NOT NULL AND effect_version = 1
            """
        )
        conn1.commit()
    finally:
        conn1.close()
    with pytest.raises(RecoveryVerificationError) as exc1:
        backup_consistent_recovery(out_dir=tmp_path / "bak_weak_idx", data_dir=d1)
    assert exc1.value.code == "INTEGRITY_CHECK_FAILED"

    # Sample 2: Rename futu_refresh_inbox.updated_at -> old_updated_at in pm_operation_state.sqlite3
    d2 = tmp_path / "renamed_op_col"
    _seed_full_runtime_dir(d2)
    conn2 = sqlite3.connect(d2 / "pm_operation_state.sqlite3")
    try:
        conn2.execute("ALTER TABLE futu_refresh_inbox RENAME COLUMN updated_at TO old_updated_at")
        conn2.commit()
    finally:
        conn2.close()
    with pytest.raises(RecoveryVerificationError) as exc2:
        backup_consistent_recovery(out_dir=tmp_path / "bak_op_col", data_dir=d2)
    assert exc2.value.code == "INTEGRITY_CHECK_FAILED"

    # Sample 3: Rename cash_flow_effects.updated_at -> old_updated_at in cash_flow_effects.sqlite3
    d3 = tmp_path / "renamed_eff_col"
    _seed_full_runtime_dir(d3)
    conn3 = sqlite3.connect(d3 / "cash_flow_effects.sqlite3")
    try:
        conn3.execute("ALTER TABLE cash_flow_effects RENAME COLUMN updated_at TO old_updated_at")
        conn3.commit()
    finally:
        conn3.close()
    with pytest.raises(RecoveryVerificationError) as exc3:
        backup_consistent_recovery(out_dir=tmp_path / "bak_eff_col", data_dir=d3)
    assert exc3.value.code == "INTEGRITY_CHECK_FAILED"

    # Sample 4: Rename holdings.row_version -> old_row_version in portfolio.sqlite3
    d4 = tmp_path / "renamed_port_col"
    _seed_full_runtime_dir(d4)
    conn4 = sqlite3.connect(d4 / "portfolio.sqlite3")
    try:
        conn4.execute("ALTER TABLE holdings RENAME COLUMN row_version TO old_row_version")
        conn4.commit()
    finally:
        conn4.close()
    with pytest.raises(RecoveryVerificationError) as exc4:
        backup_consistent_recovery(out_dir=tmp_path / "bak_port_col", data_dir=d4)
    assert exc4.value.code == "INTEGRITY_CHECK_FAILED"


def test_finding_10_failed_nav_receipt_unique_valuation_ref_verified_on_backup_and_restore(tmp_path, monkeypatch):
    """Finding 10: failed daily-nav-job receipt valuation_ref (with NO nav_history row) MUST be verified."""
    from src.app.nav_valuation_evidence_service import NavValuationEvidenceStore
    from src.domain.snapshot_contracts import NormalizedValuationRow, NormalizedValuationSnapshot

    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    monkeypatch.delenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", raising=False)

    data_dir = tmp_path / "receipt_ref_data"
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    storage.accounts.create_account(account_id="lx", display_name="LX")

    # Create valid valuation evidence for 2026-05-15 (NO nav_history row on this date!)
    holdings_digest = "c" * 64
    norm_val = NormalizedValuationSnapshot._from_valuation_service(
        account="lx",
        rows=(
            NormalizedValuationRow(
                record_id="h_1",
                account="lx",
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                asset_type="cash",
                normalized_type="cash",
                broker="IBKR",
                quantity=Decimal("1000.00"),
                avg_cost=None,
                currency="CNY",
                asset_class="现金",
                industry=None,
                tags=(),
                price=Decimal("1"),
                cny_price=Decimal("1"),
                market_value_cny=Decimal("1000.00"),
                source="record_nav",
            ),
        ),
        shares=Decimal("1000"),
        holdings_provenance={"normalized_holdings_digest": holdings_digest},
    )
    ev_store = NavValuationEvidenceStore(root=data_dir / "nav_valuation_evidence")
    prepared = ev_store.prepare(
        account="lx",
        nav_date=date(2026, 5, 15),
        source_run_id="run-cf-blocked-1",
        snapshot_time="2026-05-15T16:00:00+08:00",
        holdings_digest=holdings_digest,
        cash_flow_financial_fingerprint="d" * 64,
        source_effect_store_revision="rev-1",
        normalized_valuation=norm_val,
        preparation="cash_flow_gate_failure",
    )
    saved = ev_store.save(prepared)
    val_ref = saved["valuation_ref"]
    ev_digest = saved["artifact_digest"]

    op_store = OperationStateStore(db_path=data_dir / "pm_operation_state.sqlite3", data_dir=data_dir)
    op_store.enqueue_nav_receipt(
        receipt_key="nav:run-cf-blocked-1",
        payload={
            "success": False,
            "status": "failed",
            "date": "2026-05-15",
            "run_id": "run-cf-blocked-1",
            "items": [
                {
                    "account": "lx",
                    "date": "2026-05-15",
                    "success": False,
                    "status": "failed",
                    "valuation_ref": val_ref,
                    "valuation_evidence_digest": ev_digest,
                }
            ],
        },
    )

    # Control: evidence file exists -> backup & restore succeed, reverse-lookup count >= 1
    backup_ok = tmp_path / "bak_receipt_ok"
    bak_res = backup_consistent_recovery(out_dir=backup_ok, data_dir=data_dir)
    assert bak_res["success"] is True
    assert bak_res["verification"]["nav_valuation_evidence_referenced_count"] == 1
    assert bak_res["verification"]["nav_receipt_valuation_evidence_referenced_count"] == 1

    restored_dir = tmp_path / "restored_receipt_ok"
    restore_res = restore_consistent_recovery(
        from_dir=backup_ok,
        target_data_dir=restored_dir,
        expected_manifest_sha256=bak_res["manifest_sha256"],
        verify_only=False,
        confirm=True,
    )
    assert restore_res["applied"] is True
    loaded_restored = NavValuationEvidenceStore(root=restored_dir / "nav_valuation_evidence").load(
        val_ref,
        expected_account="lx",
        expected_nav_date="2026-05-15",
    )
    assert loaded_restored["artifact_digest"] == ev_digest

    # Negative: delete the referenced evidence file -> backup MUST fail with MISSING_RECOVERY_ARTIFACT
    ev_file = next((data_dir / "nav_valuation_evidence").rglob("*.json"))
    ev_file.unlink()
    with pytest.raises(RecoveryVerificationError) as exc_missing:
        backup_consistent_recovery(out_dir=tmp_path / "bak_receipt_missing", data_dir=data_dir)
    assert exc_missing.value.code == "MISSING_RECOVERY_ARTIFACT"


def test_finding_12_cold_start_init_rejects_leftover_compensation_queue_and_evidence(tmp_path, monkeypatch):
    """Finding 12: cold-start init rejects leftover compensation_tasks.jsonl / evidence; allows clean dir & locks."""
    from src.app.compensation_service import CompensationService
    from src.domain.holding_mutations import HoldingTarget
    from src.models import AssetType, Holding

    monkeypatch.delenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", raising=False)

    # 1. Directory with NO DBs, but leftover compensation_tasks.jsonl from an old ledger
    dirty_comp_dir = tmp_path / "dirty_comp"
    dirty_comp_dir.mkdir()
    comp_svc = CompensationService(queue_file=dirty_comp_dir / "compensation_tasks.jsonl")
    target = HoldingTarget.from_holdings(
        base=None,
        target=Holding(
            asset_id="000001",
            asset_name="平安银行",
            asset_type=AssetType.A_STOCK,
            account="a",
            broker="manual",
            quantity=20,
            currency="CNY",
        ),
        owned_fields={"asset_name", "asset_type", "quantity", "currency"},
    )
    comp_svc.record(
        operation_type="HOLDING_TARGET_SET",
        account="a",
        payload={"targets": [{"type": "HOLDING_TARGET_SET", "mutation": target.to_payload()}]},
        error="simulated prior ledger failure",
    )
    with pytest.raises(RecoveryVerificationError) as exc_comp:
        init_sqlite_storage(cutover_date="2026-01-01", data_dir=dirty_comp_dir, confirm=True)
    assert exc_comp.value.code == "MIXED_STORAGE_STATE"
    assert not (dirty_comp_dir / "portfolio.sqlite3").exists()
    assert not (dirty_comp_dir / "cash_flow_effects.sqlite3").exists()
    assert not (dirty_comp_dir / "pm_operation_state.sqlite3").exists()

    # 2. Directory with leftover futu_sync_receipts or nav_valuation_evidence -> also rejected
    for artifact in ("futu_sync_receipts", "nav_valuation_evidence"):
        dirty_ev_dir = tmp_path / f"dirty_{artifact}"
        (dirty_ev_dir / artifact).mkdir(parents=True)
        with pytest.raises(RecoveryVerificationError) as exc_ev:
            init_sqlite_storage(cutover_date="2026-01-01", data_dir=dirty_ev_dir, confirm=True)
        assert exc_ev.value.code == "MIXED_STORAGE_STATE"
        assert not (dirty_ev_dir / "portfolio.sqlite3").exists()

    # 3. Clean directory (with only locks/) succeeds and idempotent empty retry succeeds
    clean_dir = tmp_path / "clean_cold_start"
    (clean_dir / "locks").mkdir(parents=True)
    res1 = init_sqlite_storage(cutover_date="2026-01-01", data_dir=clean_dir, confirm=True)
    assert res1["success"] is True
    assert res1["portfolio_write_seq"] == 0
    res2 = init_sqlite_storage(cutover_date="2026-01-01", data_dir=clean_dir, confirm=True)
    assert res2["success"] is True


def test_finding_23_init_enforces_cutover_config_consistency_and_strict_date(tmp_path, monkeypatch, capsys):
    """Finding 23: init rejects cutover mismatch, trailing junk, missing CLI config; matching config passes NAV gate."""
    from types import SimpleNamespace
    from scripts import pm as pm_cli
    from src.app.nav_record_service import NavRecordService

    data_dir = tmp_path / "cutover_data"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"data:\n  dir: {data_dir}\nstorage:\n  backend: sqlite\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("PM_DATA_DIR", raising=False)
    monkeypatch.delenv("PM_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)

    # 1. Mismatched PM_CASH_FLOW_EFFECTS_CUTOVER_DATE=2026-03-01 vs arg 2026-01-01 -> rejected, zero DBs created
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-03-01")
    monkeypatch.setattr(config, "_cached_config", None)
    with pytest.raises(RecoveryVerificationError) as exc_mis:
        init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    assert exc_mis.value.code == "CUTOVER_DATE_MISMATCH"
    assert not (data_dir / "portfolio.sqlite3").exists()

    rc = pm_cli.main([
        "storage", "init",
        "--backend", "sqlite",
        "--cutover-date", "2026-01-01",
        "--confirm", "--json",
    ])
    assert rc == 1
    out_mis = json.loads(capsys.readouterr().out)
    assert out_mis["code"] == "CUTOVER_DATE_MISMATCH"
    assert not (data_dir / "portfolio.sqlite3").exists()

    # 2. Trailing garbage in argument or config MUST be rejected (no [:10] truncation!)
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    monkeypatch.setattr(config, "_cached_config", None)
    for bad_date in ("2026-01-01garbage", "2026-01-01T00:00:00", "2026-1-1"):
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            init_sqlite_storage(cutover_date=bad_date, data_dir=data_dir, confirm=True)
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01garbage")
    monkeypatch.setattr(config, "_cached_config", None)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)

    # 3. Missing config on CLI pm storage init MUST fail closed before creating DBs
    monkeypatch.delenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", raising=False)
    monkeypatch.setattr(config, "_cached_config", None)
    rc_missing = pm_cli.main([
        "storage", "init",
        "--backend", "sqlite",
        "--cutover-date", "2026-01-01",
        "--confirm", "--json",
    ])
    assert rc_missing == 1
    out_missing = json.loads(capsys.readouterr().out)
    assert out_missing["code"] == "CUTOVER_DATE_CONFIG_REQUIRED"
    assert not (data_dir / "portfolio.sqlite3").exists()

    # 4. Matching config succeeds and immediately passes NavRecordService._configured_effect_service() gate
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    monkeypatch.setattr(config, "_cached_config", None)
    rc_ok = pm_cli.main([
        "storage", "init",
        "--backend", "sqlite",
        "--cutover-date", "2026-01-01",
        "--confirm", "--json",
    ])
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["success"] is True

    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    nav_svc = NavRecordService(manager=SimpleNamespace(), storage=storage)
    effect_svc = nav_svc._configured_effect_service()
    assert effect_svc is not None
    assert effect_svc.store.cutover_date == date(2026, 1, 1)


def test_finding_25_futu_receipt_digest_detects_exact_quantity_tail_drift_and_legacy_compat(tmp_path, monkeypatch):
    """Finding 25: futu_holdings_digest catches 12th-decimal drift; legacy v1 accepted only for float-exact rows."""
    from src.app.futu_sync_evidence import (
        FUTU_HOLDINGS_DIGEST_VERSION,
        futu_holdings_digest_legacy_v1,
        futu_holdings_digest_matches,
    )

    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    monkeypatch.delenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", raising=False)

    data_dir = tmp_path / "futu_prec_data"
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type="us_stock",
        quantity="123456789012.123456789012",
        currency="USD",
        asset_class="美国资产",
    )

    holdings_before = storage.get_holdings_fresh(account="lx")
    digest_v2 = futu_holdings_digest(holdings_before)
    receipt = {
        "success": True,
        "account": "lx",
        "holdings_digest": digest_v2,
        "holdings_digest_version": FUTU_HOLDINGS_DIGEST_VERSION,
    }
    FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts").save("lx", "run-hi-1", receipt)
    assert futu_holdings_digest_matches(receipt, holdings_before) is True

    # Backup succeeds when exact quantity matches receipt
    bak_ok = backup_consistent_recovery(out_dir=tmp_path / "bak_futu_ok", data_dir=data_dir)
    assert bak_ok["success"] is True

    # Legacy v1 float digest MUST NOT be accepted for float-lossy high-precision holdings
    legacy_receipt_lossy = {
        "success": True,
        "account": "lx",
        "holdings_digest": futu_holdings_digest_legacy_v1(holdings_before),
    }
    assert futu_holdings_digest_matches(legacy_receipt_lossy, holdings_before) is False

    # Mutate only the 12th decimal digit (012 -> 013): float projection is identical, but v2 digest MUST differ!
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            "UPDATE holdings SET quantity = '123456789012.123456789013' WHERE asset_id = 'AAPL'"
        )
    holdings_after = storage.get_holdings_fresh(account="lx")
    assert futu_holdings_digest(holdings_after) != digest_v2
    assert futu_holdings_digest_matches(receipt, holdings_after) is False

    # Recovery backup MUST reject the drifted receipt
    with pytest.raises(RecoveryVerificationError) as exc_drift:
        backup_consistent_recovery(out_dir=tmp_path / "bak_futu_drift", data_dir=data_dir)
    assert exc_drift.value.code == "FUTU_RECEIPT_DIGEST_MISMATCH"

    # Legacy unversioned v1 receipt STILL works for normal float-exact holdings
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("UPDATE holdings SET quantity = '100.5' WHERE asset_id = 'AAPL'")
    holdings_exact = storage.get_holdings_fresh(account="lx")
    legacy_receipt_exact = {
        "success": True,
        "account": "lx",
        "holdings_digest": futu_holdings_digest_legacy_v1(holdings_exact),
    }
    assert futu_holdings_digest_matches(legacy_receipt_exact, holdings_exact) is True
    FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts").save("lx", "run-leg-1", legacy_receipt_exact)
    bak_leg = backup_consistent_recovery(out_dir=tmp_path / "bak_futu_legacy", data_dir=data_dir)
    assert bak_leg["success"] is True


def test_finding_09_workflow_column_defaults_notnull_and_post_restore_accept_claim(tmp_path, monkeypatch):
    """Finding 09: missing/wrong defaults & NOT NULL drift in workflow DB fail backup+restore; equivalent defaults & normal restore accept/claim pass."""
    import hashlib
    import shutil

    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    monkeypatch.delenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", raising=False)

    def _rebuild_futu_refresh_inbox(db_path: Path, attempt_col_ddl: str, extra_cols: str = "", result_col_ddl: str = "result_json TEXT") -> None:
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                f"""
                DROP TABLE futu_refresh_inbox;
                CREATE TABLE futu_refresh_inbox (
                    account TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending', 'running', 'completed')),
                    {attempt_col_ddl},
                    next_attempt_at TEXT NOT NULL,
                    {result_col_ddl},
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL{extra_cols},
                    PRIMARY KEY(account, request_id)
                );
                CREATE INDEX idx_futu_refresh_due
                ON futu_refresh_inbox(state, next_attempt_at);
                """
            )
            conn.commit()
        finally:
            conn.close()

    # 1. Exact Finding 09 repro: remove DEFAULT 0 from futu_refresh_inbox.attempt_count
    d_missing_def = tmp_path / "missing_default_data"
    _seed_full_runtime_dir(d_missing_def)
    _rebuild_futu_refresh_inbox(
        d_missing_def / "pm_operation_state.sqlite3",
        "attempt_count INTEGER NOT NULL",
    )
    with pytest.raises(RecoveryVerificationError) as exc_bak:
        backup_consistent_recovery(out_dir=tmp_path / "bak_missing_def", data_dir=d_missing_def)
    assert exc_bak.value.code == "INTEGRITY_CHECK_FAILED"
    assert "attempt_count" in str(exc_bak.value)

    # Also verify restore rejects a bundle whose pm_operation_state.sqlite3 was tampered (even with valid manifest sha256)
    d_good = tmp_path / "good_data"
    _seed_full_runtime_dir(d_good)
    bak_good = tmp_path / "bak_good"
    res_good = backup_consistent_recovery(out_dir=bak_good, data_dir=d_good)
    assert res_good["success"] is True

    bak_tampered = tmp_path / "bak_tampered"
    shutil.copytree(bak_good, bak_tampered)
    tampered_op = bak_tampered / "pm_operation_state.sqlite3"
    _rebuild_futu_refresh_inbox(tampered_op, "attempt_count INTEGER NOT NULL")
    manifest_path = bak_tampered / "manifest.json"
    manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_obj["files"]["pm_operation_state.sqlite3"]["sha256"] = hashlib.sha256(
        tampered_op.read_bytes()
    ).hexdigest()
    manifest_obj["files"]["pm_operation_state.sqlite3"]["size_bytes"] = tampered_op.stat().st_size
    manifest_path.write_text(json.dumps(manifest_obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tampered_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()

    with pytest.raises(RecoveryVerificationError) as exc_restore:
        restore_consistent_recovery(
            from_dir=bak_tampered,
            target_data_dir=tmp_path / "restore_tampered_target",
            expected_manifest_sha256=tampered_sha,
            verify_only=False,
            confirm=True,
        )
    assert exc_restore.value.code == "INTEGRITY_CHECK_FAILED"
    assert "attempt_count" in str(exc_restore.value)

    # 2. Wrong default (DEFAULT 1), weakened NOT NULL, tightened nullable column, extra NOT NULL without default
    for label, attempt_ddl, extra_cols, result_ddl in (
        ("wrong_default", "attempt_count INTEGER NOT NULL DEFAULT 1", "", "result_json TEXT"),
        ("weak_notnull", "attempt_count INTEGER DEFAULT 0", "", "result_json TEXT"),
        ("tight_nullable", "attempt_count INTEGER NOT NULL DEFAULT 0", "", "result_json TEXT NOT NULL"),
        ("extra_notnull", "attempt_count INTEGER NOT NULL DEFAULT 0", ", extra_req TEXT NOT NULL", "result_json TEXT"),
    ):
        d_bad = tmp_path / f"bad_{label}"
        _seed_full_runtime_dir(d_bad)
        _rebuild_futu_refresh_inbox(
            d_bad / "pm_operation_state.sqlite3",
            attempt_ddl,
            extra_cols=extra_cols,
            result_col_ddl=result_ddl,
        )
        with pytest.raises(RecoveryVerificationError) as exc_bad:
            backup_consistent_recovery(out_dir=tmp_path / f"bak_{label}", data_dir=d_bad)
        assert exc_bad.value.code == "INTEGRITY_CHECK_FAILED", label

    # 3. Equivalent default expressions (DEFAULT (0), DEFAULT '0') MUST be accepted
    d_equiv = tmp_path / "equiv_default_data"
    _seed_full_runtime_dir(d_equiv)
    _rebuild_futu_refresh_inbox(
        d_equiv / "pm_operation_state.sqlite3",
        "attempt_count INTEGER NOT NULL DEFAULT (0)",
    )
    bak_equiv = tmp_path / "bak_equiv"
    res_equiv = backup_consistent_recovery(out_dir=bak_equiv, data_dir=d_equiv)
    assert res_equiv["success"] is True

    # 4. Positive end-to-end: normal backup -> restore -> accept_futu_refresh & claim_futu_refresh
    restored_dir = tmp_path / "restored_runtime"
    res_restore = restore_consistent_recovery(
        from_dir=bak_good,
        target_data_dir=restored_dir,
        expected_manifest_sha256=res_good["manifest_sha256"],
        verify_only=False,
        confirm=True,
    )
    assert res_restore["applied"] is True
    op_store = OperationStateStore(db_path=restored_dir / "pm_operation_state.sqlite3")
    op_store.accept_futu_refresh(account="lx", request_id="probe")
    claimed = op_store.claim_futu_refresh()
    assert claimed is not None
    assert claimed["account"] == "lx"
    assert claimed["request_id"] == "probe"
    assert int(claimed["attempt_count"]) == 0
    # After claim, DB state is running with attempt_count incremented to 1
    conn_check = sqlite3.connect(restored_dir / "pm_operation_state.sqlite3")
    try:
        row = conn_check.execute(
            "SELECT state, attempt_count FROM futu_refresh_inbox WHERE account = 'lx' AND request_id = 'probe'"
        ).fetchone()
        assert row == ("running", 1)
    finally:
        conn_check.close()


def test_finding_30_recovery_rejects_column_type_affinity_drift_and_verifies_roundtrip(tmp_path):
    """Finding 30: Recovery rejects column type affinity drift in operation & portfolio DBs while allowing equivalent types."""
    import hashlib
    import shutil
    from src.snapshot_models import HoldingSnapshot

    def _rebuild_refresh_request_id_type(op_db: Path, request_id_type: str, attempt_type: str = "INTEGER") -> None:
        conn = sqlite3.connect(op_db)
        try:
            conn.executescript(
                f"""
                PRAGMA foreign_keys = OFF;
                BEGIN IMMEDIATE;
                DROP TABLE futu_refresh_inbox;
                CREATE TABLE futu_refresh_inbox (
                    account TEXT NOT NULL,
                    request_id {request_id_type} NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending', 'running', 'completed')),
                    attempt_count {attempt_type} NOT NULL DEFAULT 0,
                    next_attempt_at TEXT NOT NULL,
                    result_json TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(account, request_id)
                );
                CREATE INDEX idx_futu_refresh_due
                ON futu_refresh_inbox(state, next_attempt_at);
                COMMIT;
                PRAGMA foreign_keys = ON;
                """
            )
        finally:
            conn.close()

    def _rebuild_snapshot_quantity_type(portfolio_db: Path, quantity_type: str) -> None:
        conn = sqlite3.connect(portfolio_db)
        try:
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'holdings_snapshot'"
            ).fetchone()[0]
            drifted_ddl = ddl.replace("quantity            TEXT NOT NULL", f"quantity            {quantity_type} NOT NULL")
            assert drifted_ddl != ddl
            conn.executescript(
                f"""
                PRAGMA foreign_keys = OFF;
                BEGIN IMMEDIATE;
                DROP TABLE holdings_snapshot;
                {drifted_ddl};
                CREATE INDEX idx_holdings_snapshot_account_asof
                ON holdings_snapshot(account, as_of);
                COMMIT;
                PRAGMA foreign_keys = ON;
                """
            )
        finally:
            conn.close()

    def _rehash_bundle(bundle_dir: Path, filename: str) -> str:
        manifest_path = bundle_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        file_path = bundle_dir / filename
        manifest["files"][filename]["sha256"] = hashlib.sha256(file_path.read_bytes()).hexdigest()
        manifest["files"][filename]["size_bytes"] = file_path.stat().st_size
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return hashlib.sha256(manifest_path.read_bytes()).hexdigest()

    # Baseline clean runtime + clean backup
    clean_dir = tmp_path / "clean_runtime"
    _seed_full_runtime_dir(clean_dir)
    clean_bak = tmp_path / "clean_bak"
    bak_ok = backup_consistent_recovery(out_dir=clean_bak, data_dir=clean_dir)
    assert bak_ok["success"] is True

    # 1. futu_refresh_inbox.request_id TEXT -> INTEGER rejected at backup AND restore (even with recomputed manifest)
    d_op_drift = tmp_path / "op_drift"
    _seed_full_runtime_dir(d_op_drift)
    _rebuild_refresh_request_id_type(d_op_drift / "pm_operation_state.sqlite3", "INTEGER")
    with pytest.raises(RecoveryVerificationError) as exc_op_bak:
        backup_consistent_recovery(out_dir=tmp_path / "bak_op_drift", data_dir=d_op_drift)
    assert exc_op_bak.value.code == "INTEGRITY_CHECK_FAILED"
    assert "request_id" in str(exc_op_bak.value) and "affinity" in str(exc_op_bak.value)

    tampered_op_bundle = tmp_path / "tampered_op_bundle"
    shutil.copytree(clean_bak, tampered_op_bundle)
    _rebuild_refresh_request_id_type(tampered_op_bundle / "pm_operation_state.sqlite3", "INTEGER")
    tampered_op_sha = _rehash_bundle(tampered_op_bundle, "pm_operation_state.sqlite3")
    with pytest.raises(RecoveryVerificationError) as exc_op_res:
        restore_consistent_recovery(
            from_dir=tampered_op_bundle,
            target_data_dir=tmp_path / "restore_op_drift",
            expected_manifest_sha256=tampered_op_sha,
            verify_only=False,
            confirm=True,
        )
    assert exc_op_res.value.code == "INTEGRITY_CHECK_FAILED"
    assert "request_id" in str(exc_op_res.value)

    # 2. holdings_snapshot.quantity TEXT -> REAL rejected at backup AND restore
    d_port_drift = tmp_path / "port_drift"
    _seed_full_runtime_dir(d_port_drift)
    _rebuild_snapshot_quantity_type(d_port_drift / "portfolio.sqlite3", "REAL")
    with pytest.raises(RecoveryVerificationError) as exc_port_bak:
        backup_consistent_recovery(out_dir=tmp_path / "bak_port_drift", data_dir=d_port_drift)
    assert exc_port_bak.value.code == "INTEGRITY_CHECK_FAILED"
    assert "quantity" in str(exc_port_bak.value) and "affinity" in str(exc_port_bak.value)

    tampered_port_bundle = tmp_path / "tampered_port_bundle"
    shutil.copytree(clean_bak, tampered_port_bundle)
    _rebuild_snapshot_quantity_type(tampered_port_bundle / "portfolio.sqlite3", "REAL")
    tampered_port_sha = _rehash_bundle(tampered_port_bundle, "portfolio.sqlite3")
    with pytest.raises(RecoveryVerificationError) as exc_port_res:
        restore_consistent_recovery(
            from_dir=tampered_port_bundle,
            target_data_dir=tmp_path / "restore_port_drift",
            expected_manifest_sha256=tampered_port_sha,
            verify_only=False,
            confirm=True,
        )
    assert exc_port_res.value.code == "INTEGRITY_CHECK_FAILED"
    assert "quantity" in str(exc_port_res.value)

    # 3. Equivalent SQLite type declarations preserving affinity (VARCHAR(64) -> TEXT, INT -> INTEGER) pass
    d_equiv = tmp_path / "equiv_types"
    _seed_full_runtime_dir(d_equiv)
    _rebuild_refresh_request_id_type(
        d_equiv / "pm_operation_state.sqlite3",
        "VARCHAR(64)",
        attempt_type="INT",
    )
    _rebuild_snapshot_quantity_type(d_equiv / "portfolio.sqlite3", "VARCHAR(64)")
    equiv_res = backup_consistent_recovery(out_dir=tmp_path / "bak_equiv_types", data_dir=d_equiv)
    assert equiv_res["success"] is True

    # 4. Positive end-to-end: normal restore preserves distinct text request_ids ('001' vs '1')
    #    and exact 12-decimal snapshot quantity round-trip
    restored_dir = tmp_path / "restored_f30"
    res_restore = restore_consistent_recovery(
        from_dir=clean_bak,
        target_data_dir=restored_dir,
        expected_manifest_sha256=bak_ok["manifest_sha256"],
        verify_only=False,
        confirm=True,
    )
    assert res_restore["applied"] is True

    op_store = OperationStateStore(db_path=restored_dir / "pm_operation_state.sqlite3")
    op_store.accept_futu_refresh(account="lx", request_id="001")
    op_store.accept_futu_refresh(account="lx", request_id="1")
    c1 = op_store.claim_futu_refresh()
    c2 = op_store.claim_futu_refresh()
    assert c1 is not None and c2 is not None
    assert {c1["request_id"], c2["request_id"]} == {"001", "1"}

    storage = SqliteStorage(db_path=restored_dir / "portfolio.sqlite3", data_dir=restored_dir)
    exact_qty = Decimal("12345.123456789123")
    snap = HoldingSnapshot(
        as_of="2026-06-25",
        account="lx",
        asset_id="AAPL",
        broker="IBKR",
        quantity=exact_qty,
        currency="CNY",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("12345.12"),
        dedup_key="lx:2026-06-25:IBKR:AAPL",
    )
    r1 = storage.batch_upsert_holding_snapshots([snap], dry_run=False)
    assert r1["created"] == 1
    fresh = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-25")[0]
    assert fresh.exact_quantity == exact_qty
    r2 = storage.batch_upsert_holding_snapshots([snap], dry_run=False)
    assert r2["created"] == 0 and r2["updated"] == 0 and r2["unchanged"] == 1


def test_finding_31_delete_chain_recomputes_versioned_source_digests(tmp_path, monkeypatch):
    """Finding 31: Backup, restore, and preview recompute versioned source_hash across all delete-chain versions."""
    import hashlib
    import shutil
    from src.app.business_calendar_service import BusinessCalendarService
    from src.app.cash_flow_effect_service import CashFlowEffectService

    offline_calendar = BusinessCalendarService(
        market_days=lambda day: {"CN": day.weekday() < 5, "HK": day.weekday() < 5, "US": day.weekday() < 5}
    )

    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    monkeypatch.setattr(config, "_cached_config", None)

    data_dir = tmp_path / "f31_runtime"
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=Decimal("2000.00"),
            currency="CNY",
        )
    )
    flow = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 10),
            account="lx",
            broker="IBKR",
            amount=Decimal("500.00"),
            currency="CNY",
            source="manual",
        )
    )
    eff_store = CashFlowEffectStore(data_dir / "cash_flow_effects.sqlite3")
    service = CashFlowEffectService(
        storage=storage,
        store=eff_store,
        calendar=offline_calendar,
    )

    # Scan v1 and mark applied (representing 500 CNY deposit already reflected in 2000 CNY cash)
    service.scan(account="lx", enqueue_receipts=False)
    v1 = eff_store.get_latest_for_record(flow.record_id)
    assert v1 is not None and v1["version"] == 1
    eff_store.update_effect(
        v1["effect_id"],
        state="applied",
        event_type="test_applied",
        expected_states={"pending"},
    )

    # Delete primary cash_flow row and scan to create v2 pending/apply deletion version
    assert storage.delete_cash_flow_by_record_id(flow.record_id) is True
    service.scan(account="lx", enqueue_receipts=False)
    v2 = eff_store.get_latest_for_record(flow.record_id)
    assert v2 is not None and v2["version"] == 2
    assert v2["source"]["deleted"] is True
    assert v2["mode"] == "apply"

    # Baseline preview on clean chain: undo 500 deposit -> 2000 - 500 = 1500
    preview_clean = service.preview(v2["effect_id"], external_action="apply_delta")
    assert preview_clean["targets"][0]["quantity"] == 1500.0

    # Clean backup & restore succeed (even though deleted cash_flow is absent from primary DB)
    clean_bak = tmp_path / "f31_clean_bak"
    bak_ok = backup_consistent_recovery(out_dir=clean_bak, data_dir=data_dir)
    assert bak_ok["success"] is True

    restored_dir = tmp_path / "f31_restored"
    res_ok = restore_consistent_recovery(
        from_dir=clean_bak,
        target_data_dir=restored_dir,
        expected_manifest_sha256=bak_ok["manifest_sha256"],
        verify_only=False,
        confirm=True,
    )
    assert res_ok["applied"] is True
    restored_storage = SqliteStorage(
        db_path=restored_dir / "portfolio.sqlite3",
        data_dir=restored_dir,
    )
    restored_service = CashFlowEffectService(
        storage=restored_storage,
        store=CashFlowEffectStore(restored_dir / "cash_flow_effects.sqlite3"),
        calendar=offline_calendar,
    )
    preview_restored = restored_service.preview(v2["effect_id"], external_action="apply_delta")
    assert preview_restored["targets"][0]["quantity"] == 1500.0

    # Tamper ONLY v1.source_json signed_amount '500.00' -> '900.00' (keep columns, hashes, v2 link)
    def _tamper_v1(eff_db: Path, *, also_tamper_col: bool = False, bad_contract: str | None = None) -> None:
        conn = sqlite3.connect(eff_db)
        try:
            raw_json = conn.execute(
                "SELECT source_json FROM cash_flow_effects WHERE effect_id = ?",
                (v1["effect_id"],),
            ).fetchone()[0]
            tampered = json.loads(raw_json)
            if bad_contract is not None:
                conn.execute(
                    "UPDATE cash_flow_effects SET hash_contract_version = ? WHERE effect_id = ?",
                    (bad_contract, v1["effect_id"]),
                )
            else:
                tampered["signed_amount"] = "900.00"
                conn.execute(
                    "UPDATE cash_flow_effects SET source_json = ? WHERE effect_id = ?",
                    (json.dumps(tampered, ensure_ascii=False, sort_keys=True, separators=(",", ":")), v1["effect_id"]),
                )
                if also_tamper_col:
                    conn.execute(
                        "UPDATE cash_flow_effects SET signed_amount = '900.00' WHERE effect_id = ?",
                        (v1["effect_id"],),
                    )
            conn.commit()
        finally:
            conn.close()

    def _rehash_eff(bundle_dir: Path) -> str:
        manifest_path = bundle_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        eff_file = bundle_dir / "cash_flow_effects.sqlite3"
        manifest["files"]["cash_flow_effects.sqlite3"]["sha256"] = hashlib.sha256(eff_file.read_bytes()).hexdigest()
        manifest["files"]["cash_flow_effects.sqlite3"]["size_bytes"] = eff_file.stat().st_size
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return hashlib.sha256(manifest_path.read_bytes()).hexdigest()

    # Case A: tamper v1.source_json only -> rejected at backup, restore, AND live preview
    tampered_bundle = tmp_path / "f31_tampered_bundle"
    shutil.copytree(clean_bak, tampered_bundle)
    _tamper_v1(tampered_bundle / "cash_flow_effects.sqlite3", also_tamper_col=False)
    tampered_sha = _rehash_eff(tampered_bundle)
    with pytest.raises(RecoveryVerificationError) as exc_res_a:
        restore_consistent_recovery(
            from_dir=tampered_bundle,
            target_data_dir=tmp_path / "f31_restore_bad_a",
            expected_manifest_sha256=tampered_sha,
            verify_only=False,
            confirm=True,
        )
    assert exc_res_a.value.code == "EFFECT_VERSION_CHAIN_BROKEN"

    # Case B: tamper v1.source_json AND signed_amount column -> still caught by digest recomputation
    tampered_dir = tmp_path / "f31_tampered_runtime"
    shutil.copytree(data_dir, tampered_dir)
    _tamper_v1(tampered_dir / "cash_flow_effects.sqlite3", also_tamper_col=True)
    with pytest.raises(RecoveryVerificationError) as exc_bak_b:
        backup_consistent_recovery(out_dir=tmp_path / "f31_bak_bad_b", data_dir=tampered_dir)
    assert exc_bak_b.value.code == "EFFECT_VERSION_CHAIN_BROKEN"

    # Live preview on tampered DB must refuse (never compute 1100.0)
    tampered_service = CashFlowEffectService(
        storage=SqliteStorage(db_path=tampered_dir / "portfolio.sqlite3", data_dir=tampered_dir),
        store=CashFlowEffectStore(tampered_dir / "cash_flow_effects.sqlite3"),
        calendar=offline_calendar,
    )
    with pytest.raises(ValueError, match="source_hash mismatch"):
        tampered_service.preview(v2["effect_id"], external_action="apply_delta")

    # Case C: unknown hash_contract_version rejected
    tampered_contract_bundle = tmp_path / "f31_bad_contract_bundle"
    shutil.copytree(clean_bak, tampered_contract_bundle)
    _tamper_v1(tampered_contract_bundle / "cash_flow_effects.sqlite3", bad_contract="cash-flow-effects.v99")
    bad_contract_sha = _rehash_eff(tampered_contract_bundle)
    with pytest.raises(RecoveryVerificationError) as exc_res_c:
        restore_consistent_recovery(
            from_dir=tampered_contract_bundle,
            target_data_dir=tmp_path / "f31_restore_bad_c",
            expected_manifest_sha256=bad_contract_sha,
            verify_only=False,
            confirm=True,
        )
    assert exc_res_c.value.code == "EFFECT_VERSION_CHAIN_BROKEN"


def test_finding_34_current_cash_flow_version_corruption_rejected_on_preview_and_confirm(tmp_path, monkeypatch):
    """Finding 34 & 44: Current cash-flow version source_json/column corruption is rejected offline before preview and confirm."""
    import shutil
    from src.app.business_calendar_service import BusinessCalendarService
    from src.app.cash_flow_effect_service import CashFlowEffectService
    from src.app.nav_finality import NavWriteContext
    from src.models import NAVHistory

    # Explicit offline calendar declaring 2026-02-09 as a trading day (never touches OpenD).
    fixed_calendar = BusinessCalendarService(
        market_days=lambda day: {
            "CN": day == date(2026, 2, 9),
            "HK": day == date(2026, 2, 9),
            "US": day == date(2026, 2, 9),
        }
    )

    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    monkeypatch.setattr(config, "_cached_config", None)

    base_dir = tmp_path / "f34_base"
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=base_dir, confirm=True)
    storage = SqliteStorage(db_path=base_dir / "portfolio.sqlite3", data_dir=base_dir)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 2, 9),
            account="lx",
            total_value=2000.0,
            cash_value=2000.0,
            stock_value=0.0,
            fund_value=0.0,
            shares=2000.0,
            nav=1.0,
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="test_seed",
                    nav_date=date(2026, 2, 9),
                ).to_details()
            },
        )
    )
    storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=Decimal("2000.00"),
            currency="CNY",
        )
    )
    flow = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 10),
            account="lx",
            broker="IBKR",
            amount=Decimal("500.00"),
            currency="CNY",
            source="manual",
        )
    )
    eff_store = CashFlowEffectStore(base_dir / "cash_flow_effects.sqlite3")
    service = CashFlowEffectService(storage=storage, store=eff_store, calendar=fixed_calendar)
    service.scan(account="lx", enqueue_receipts=False)
    v1 = eff_store.get_latest_for_record(flow.record_id)
    assert v1 is not None and v1["version"] == 1 and v1["state"] == "pending"

    def _clone_service(name: str):
        cloned = tmp_path / name
        shutil.copytree(base_dir, cloned)
        st = SqliteStorage(db_path=cloned / "portfolio.sqlite3", data_dir=cloned)
        es = CashFlowEffectStore(cloned / "cash_flow_effects.sqlite3")
        return cloned, st, es, CashFlowEffectService(storage=st, store=es, calendar=fixed_calendar)

    def _tamper_source_json(db_path: Path, effect_id: str, new_amount: str) -> None:
        conn = sqlite3.connect(db_path)
        try:
            raw = conn.execute(
                "SELECT source_json FROM cash_flow_effects WHERE effect_id = ?",
                (effect_id,),
            ).fetchone()[0]
            payload = json.loads(raw)
            payload["signed_amount"] = new_amount
            conn.execute(
                "UPDATE cash_flow_effects SET source_json = ? WHERE effect_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")), effect_id),
            )
            conn.commit()
        finally:
            conn.close()

    def _tamper_signed_amount_col(db_path: Path, effect_id: str, new_amount: str) -> None:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE cash_flow_effects SET signed_amount = ? WHERE effect_id = ?",
                (new_amount, effect_id),
            )
            conn.commit()
        finally:
            conn.close()

    # Case 1: Tamper current v1.source_json BEFORE preview -> rejected, cash stays 2000
    d1, st1, es1, svc1 = _clone_service("f34_corrupt_before_preview_json")
    _tamper_source_json(d1 / "cash_flow_effects.sqlite3", v1["effect_id"], "900.00")
    with pytest.raises(ValueError, match="source_hash mismatch"):
        svc1.preview(v1["effect_id"], external_action="apply_delta")
    assert st1.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2000")
    assert es1.get_effect(v1["effect_id"])["state"] != "applied"

    # Case 2: Tamper current v1.signed_amount column BEFORE preview -> rejected, cash stays 2000
    d2, st2, es2, svc2 = _clone_service("f34_corrupt_before_preview_col")
    _tamper_signed_amount_col(d2 / "cash_flow_effects.sqlite3", v1["effect_id"], "900.00")
    with pytest.raises(ValueError, match="column signed_amount disagrees with source_json"):
        svc2.preview(v1["effect_id"], external_action="apply_delta")
    assert st2.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2000")
    assert es2.get_effect(v1["effect_id"])["state"] != "applied"

    # Case 3: Clean preview (2500), THEN tamper source_json BEFORE confirm -> rejected, cash stays 2000
    d3, st3, es3, svc3 = _clone_service("f34_corrupt_before_confirm_json")
    clean_prev = svc3.preview(v1["effect_id"], external_action="apply_delta")
    assert clean_prev["targets"][0]["quantity"] == 2500.0
    _tamper_source_json(d3 / "cash_flow_effects.sqlite3", v1["effect_id"], "900.00")
    with pytest.raises(ValueError, match="source_hash mismatch"):
        svc3.confirm(
            v1["effect_id"],
            preview_hash=clean_prev["preview_hash"],
            confirm=True,
            external_action="apply_delta",
        )
    assert st3.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2000")
    assert es3.get_effect(v1["effect_id"])["state"] != "applied"

    # Case 4: Clean preview (2500), THEN tamper signed_amount column BEFORE confirm -> rejected, cash stays 2000
    d4, st4, es4, svc4 = _clone_service("f34_corrupt_before_confirm_col")
    clean_prev4 = svc4.preview(v1["effect_id"], external_action="apply_delta")
    assert clean_prev4["targets"][0]["quantity"] == 2500.0
    _tamper_signed_amount_col(d4 / "cash_flow_effects.sqlite3", v1["effect_id"], "900.00")
    with pytest.raises(ValueError, match="column signed_amount disagrees with source_json"):
        svc4.confirm(
            v1["effect_id"],
            preview_hash=clean_prev4["preview_hash"],
            confirm=True,
            external_action="apply_delta",
        )
    assert st4.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2000")
    assert es4.get_effect(v1["effect_id"])["state"] != "applied"

    # Case 5: Positive control — clean preview & confirm apply exactly 500 -> 2500
    _d5, st5, es5, svc5 = _clone_service("f34_clean_confirm")
    prev5 = svc5.preview(v1["effect_id"], external_action="apply_delta")
    assert prev5["targets"][0]["quantity"] == 2500.0
    conf5 = svc5.confirm(
        v1["effect_id"],
        preview_hash=prev5["preview_hash"],
        confirm=True,
        external_action="apply_delta",
    )
    assert conf5["success"] is True
    assert conf5["effect"]["state"] == "applied"
    assert st5.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2500")
    assert es5.get_effect(v1["effect_id"])["state"] == "applied"


def test_finding_35_recovery_rejects_pk_and_unique_collation_drift_while_allowing_equivalent(tmp_path):
    """Finding 35: Backup & restore reject COLLATE NOCASE drift on PK/unique keys while allowing equivalent BINARY DDL."""
    import hashlib
    import shutil

    def _rebuild_refresh_inbox(op_db: Path, request_id_decl: str) -> None:
        conn = sqlite3.connect(op_db)
        try:
            conn.executescript(
                f"""
                PRAGMA foreign_keys = OFF;
                BEGIN IMMEDIATE;
                DROP TABLE futu_refresh_inbox;
                CREATE TABLE futu_refresh_inbox (
                    account TEXT NOT NULL,
                    request_id {request_id_decl} NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending', 'running', 'completed')),
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT NOT NULL,
                    result_json TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(account, request_id)
                );
                CREATE INDEX idx_futu_refresh_due
                ON futu_refresh_inbox(state, next_attempt_at);
                COMMIT;
                PRAGMA foreign_keys = ON;
                """
            )
        finally:
            conn.close()

    def _rehash_bundle(bundle_dir: Path, filename: str) -> str:
        manifest_path = bundle_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        file_path = bundle_dir / filename
        manifest["files"][filename]["sha256"] = hashlib.sha256(file_path.read_bytes()).hexdigest()
        manifest["files"][filename]["size_bytes"] = file_path.stat().st_size
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return hashlib.sha256(manifest_path.read_bytes()).hexdigest()

    # 1. Clean baseline: backup + restore + claim both JobA and Joba independently
    clean_dir = tmp_path / "f35_clean_runtime"
    _seed_full_runtime_dir(clean_dir)
    clean_bak = tmp_path / "f35_clean_bak"
    bak_ok = backup_consistent_recovery(out_dir=clean_bak, data_dir=clean_dir)
    assert bak_ok["success"] is True

    restored_clean = tmp_path / "f35_restored_clean"
    res_clean = restore_consistent_recovery(
        from_dir=clean_bak,
        target_data_dir=restored_clean,
        expected_manifest_sha256=bak_ok["manifest_sha256"],
        verify_only=False,
        confirm=True,
    )
    assert res_clean["applied"] is True
    op_clean = OperationStateStore(db_path=restored_clean / "pm_operation_state.sqlite3")
    op_clean.accept_futu_refresh(account="lx", request_id="JobA")
    op_clean.accept_futu_refresh(account="lx", request_id="Joba")
    c1 = op_clean.claim_futu_refresh()
    c2 = op_clean.claim_futu_refresh()
    assert c1 is not None and c2 is not None
    assert {c1["request_id"], c2["request_id"]} == {"JobA", "Joba"}

    # 2. COLLATE NOCASE on PK column rejected at backup AND at restore (even with recomputed manifest)
    nocase_dir = tmp_path / "f35_nocase_runtime"
    _seed_full_runtime_dir(nocase_dir)
    _rebuild_refresh_inbox(nocase_dir / "pm_operation_state.sqlite3", "TEXT COLLATE NOCASE")
    with pytest.raises(RecoveryVerificationError) as exc_bak_nocase:
        backup_consistent_recovery(out_dir=tmp_path / "f35_bak_nocase", data_dir=nocase_dir)
    assert exc_bak_nocase.value.code == "INTEGRITY_CHECK_FAILED"
    assert "UNIQUE" in str(exc_bak_nocase.value)

    nocase_bundle = tmp_path / "f35_nocase_bundle"
    shutil.copytree(clean_bak, nocase_bundle)
    _rebuild_refresh_inbox(nocase_bundle / "pm_operation_state.sqlite3", "TEXT COLLATE NOCASE")
    nocase_sha = _rehash_bundle(nocase_bundle, "pm_operation_state.sqlite3")
    with pytest.raises(RecoveryVerificationError) as exc_res_nocase:
        restore_consistent_recovery(
            from_dir=nocase_bundle,
            target_data_dir=tmp_path / "f35_restore_nocase",
            expected_manifest_sha256=nocase_sha,
            verify_only=False,
            confirm=True,
        )
    assert exc_res_nocase.value.code == "INTEGRITY_CHECK_FAILED"
    assert "UNIQUE" in str(exc_res_nocase.value)

    # 3. Extra sneaky UNIQUE index with COLLATE NOCASE alongside original BINARY PK also rejected
    sneaky_dir = tmp_path / "f35_sneaky_runtime"
    _seed_full_runtime_dir(sneaky_dir)
    conn_sneaky = sqlite3.connect(sneaky_dir / "pm_operation_state.sqlite3")
    try:
        conn_sneaky.execute(
            "CREATE UNIQUE INDEX idx_sneaky_nocase ON futu_refresh_inbox (account, request_id COLLATE NOCASE)"
        )
        conn_sneaky.commit()
    finally:
        conn_sneaky.close()
    with pytest.raises(RecoveryVerificationError) as exc_sneaky:
        backup_consistent_recovery(out_dir=tmp_path / "f35_bak_sneaky", data_dir=sneaky_dir)
    assert exc_sneaky.value.code == "INTEGRITY_CHECK_FAILED"

    # 4. Equivalent affinity + explicit lowercase COLLATE binary continues to pass and claim both JobA & Joba
    equiv_dir = tmp_path / "f35_equiv_runtime"
    _seed_full_runtime_dir(equiv_dir)
    _rebuild_refresh_inbox(equiv_dir / "pm_operation_state.sqlite3", "VARCHAR(64) COLLATE binary")
    equiv_bak = tmp_path / "f35_equiv_bak"
    bak_equiv = backup_consistent_recovery(out_dir=equiv_bak, data_dir=equiv_dir)
    assert bak_equiv["success"] is True

    restored_equiv = tmp_path / "f35_restored_equiv"
    res_equiv = restore_consistent_recovery(
        from_dir=equiv_bak,
        target_data_dir=restored_equiv,
        expected_manifest_sha256=bak_equiv["manifest_sha256"],
        verify_only=False,
        confirm=True,
    )
    assert res_equiv["applied"] is True
    op_equiv = OperationStateStore(db_path=restored_equiv / "pm_operation_state.sqlite3")
    op_equiv.accept_futu_refresh(account="lx", request_id="JobA")
    op_equiv.accept_futu_refresh(account="lx", request_id="Joba")
    e1 = op_equiv.claim_futu_refresh()
    e2 = op_equiv.claim_futu_refresh()
    assert e1 is not None and e2 is not None
    assert {e1["request_id"], e2["request_id"]} == {"JobA", "Joba"}


def _offline_feb9_calendar():
    from src.app.business_calendar_service import BusinessCalendarService

    return BusinessCalendarService(
        market_days=lambda day: {
            "CN": day == date(2026, 2, 9),
            "HK": day == date(2026, 2, 9),
            "US": day == date(2026, 2, 9),
        }
    )


def test_finding_38_corrupted_external_baseline_rejected_in_auto_reflection(tmp_path, monkeypatch):
    """Finding 38: Auto-reflection rejects corrupted cash_holding_external_change baselines before preview & confirm."""
    import shutil
    from src.app.cash_flow_effect_service import CashFlowEffectService
    from src.app.nav_finality import NavWriteContext
    from src.models import NAVHistory

    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    monkeypatch.setattr(config, "_cached_config", None)
    fixed_calendar = _offline_feb9_calendar()

    base_dir = tmp_path / "f38_base"
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=base_dir, confirm=True)
    storage = SqliteStorage(db_path=base_dir / "portfolio.sqlite3", data_dir=base_dir)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 2, 9),
            account="lx",
            total_value=2000.0,
            cash_value=2000.0,
            stock_value=0.0,
            fund_value=0.0,
            shares=2000.0,
            nav=1.0,
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="test_seed",
                    nav_date=date(2026, 2, 9),
                ).to_details()
            },
        )
    )
    storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=Decimal("2000.00"),
            currency="CNY",
        )
    )
    flow = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 10),
            account="lx",
            broker="IBKR",
            amount=Decimal("500.00"),
            currency="CNY",
            source="manual",
        )
    )
    eff_store = CashFlowEffectStore(base_dir / "cash_flow_effects.sqlite3")
    service = CashFlowEffectService(storage=storage, store=eff_store, calendar=fixed_calendar)
    service.scan(account="lx", enqueue_receipts=False)
    v1 = eff_store.get_latest_for_record(flow.record_id)
    ext = eff_store.get_latest_for_record(
        "holding:CNY-CASH|lx|IBKR",
        effect_kind="cash_holding_external_change",
    )
    assert v1 is not None and v1["state"] == "pending"
    assert ext is not None and ext["source"].get("last_confirmed_amount") is None

    def _clone(name: str):
        cloned = tmp_path / name
        shutil.copytree(base_dir, cloned)
        st = SqliteStorage(db_path=cloned / "portfolio.sqlite3", data_dir=cloned)
        es = CashFlowEffectStore(cloned / "cash_flow_effects.sqlite3")
        return cloned, st, es, CashFlowEffectService(storage=st, store=es, calendar=fixed_calendar)

    def _tamper_external_baseline(db_path: Path, effect_id: str, fake_baseline: str) -> None:
        conn = sqlite3.connect(db_path)
        try:
            raw = conn.execute(
                "SELECT source_json FROM cash_flow_effects WHERE effect_id = ?",
                (effect_id,),
            ).fetchone()[0]
            payload = json.loads(raw)
            payload["last_confirmed_amount"] = fake_baseline
            conn.execute(
                "UPDATE cash_flow_effects SET source_json = ? WHERE effect_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")), effect_id),
            )
            conn.commit()
        finally:
            conn.close()

    # 1. Tamper external baseline BEFORE preview (no external_action) -> rejected, cash remains 2000, not applied
    d1, st1, es1, svc1 = _clone("f38_tamper_before_preview")
    _tamper_external_baseline(d1 / "cash_flow_effects.sqlite3", ext["effect_id"], "1500.00")
    with pytest.raises(ValueError, match="source_hash mismatch"):
        svc1.preview(v1["effect_id"])
    assert st1.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2000")
    assert es1.get_effect(v1["effect_id"])["state"] != "applied"

    # 2. Tamper external column BEFORE preview (no external_action) -> rejected, cash remains 2000
    d1c, st1c, es1c, svc1c = _clone("f38_tamper_col_before_preview")
    conn = sqlite3.connect(d1c / "cash_flow_effects.sqlite3")
    try:
        conn.execute(
            "UPDATE cash_flow_effects SET signed_amount = '999.00' WHERE effect_id = ?",
            (ext["effect_id"],),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="column signed_amount disagrees with source_json"):
        svc1c.preview(v1["effect_id"])
    assert st1c.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2000")
    assert es1c.get_effect(v1["effect_id"])["state"] != "applied"

    # 3. Clean preview (2500, auto-detected apply_delta), THEN tamper external baseline BEFORE confirm -> rejected
    d2, st2, es2, svc2 = _clone("f38_tamper_before_confirm")
    clean_prev = svc2.preview(v1["effect_id"])
    assert clean_prev["targets"][0]["quantity"] == 2500.0
    assert any("auto-detected external_action=apply_delta" in w for w in clean_prev["warnings"])
    _tamper_external_baseline(d2 / "cash_flow_effects.sqlite3", ext["effect_id"], "1500.00")
    with pytest.raises(ValueError, match="source_hash mismatch"):
        svc2.confirm(v1["effect_id"], preview_hash=clean_prev["preview_hash"], confirm=True)
    assert st2.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2000")
    assert es2.get_effect(v1["effect_id"])["state"] == "previewed"

    # 4. Clean auto-detect apply_delta control (no external_action) -> 2500 applied
    _d3, st3, es3, svc3 = _clone("f38_clean_auto_apply_delta")
    prev3 = svc3.preview(v1["effect_id"])
    assert prev3["targets"][0]["quantity"] == 2500.0
    assert any("auto-detected external_action=apply_delta" in w for w in prev3["warnings"])
    conf3 = svc3.confirm(v1["effect_id"], preview_hash=prev3["preview_hash"], confirm=True)
    assert conf3["success"] is True and conf3["effect"]["state"] == "applied"
    assert st3.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2500")

    # 5. Clean auto-detect already_reflected control (manual holding updated 2000 -> 2500 before logging deposit 500)
    pre_dir = tmp_path / "f38_clean_already_reflected"
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=pre_dir, confirm=True)
    st_pre = SqliteStorage(db_path=pre_dir / "portfolio.sqlite3", data_dir=pre_dir)
    st_pre.accounts.create_account(account_id="lx", display_name="LX")
    st_pre.write_nav_record(
        NAVHistory(
            date=date(2026, 2, 9),
            account="lx",
            total_value=2000.0,
            cash_value=2000.0,
            stock_value=0.0,
            fund_value=0.0,
            shares=2000.0,
            nav=1.0,
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="test_seed",
                    nav_date=date(2026, 2, 9),
                ).to_details()
            },
        )
    )
    st_pre.upsert_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=Decimal("2000.00"),
            currency="CNY",
        )
    )
    es_pre = CashFlowEffectStore(pre_dir / "cash_flow_effects.sqlite3")
    svc_pre = CashFlowEffectService(storage=st_pre, store=es_pre, calendar=fixed_calendar)
    svc_pre.initialize_fingerprints(account="lx")
    # Operator manually edits holding to 2500 first, scan auto-accepts external change preserving baseline 2000
    st_pre.replace_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=Decimal("2500.00"),
            currency="CNY",
        )
    )
    svc_pre.scan(account="lx", enqueue_receipts=False)
    # Now operator logs the 500 deposit
    flow_pre = st_pre.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 10),
            account="lx",
            broker="IBKR",
            amount=Decimal("500.00"),
            currency="CNY",
            source="manual",
        )
    )
    svc_pre.scan(account="lx", enqueue_receipts=False)
    v_pre = es_pre.get_latest_for_record(flow_pre.record_id)
    prev_reflected = svc_pre.preview(v_pre["effect_id"])
    assert prev_reflected["targets"][0]["quantity"] == 2500.0
    assert any("auto-detected external_action=already_reflected" in w for w in prev_reflected["warnings"])
    conf_reflected = svc_pre.confirm(v_pre["effect_id"], preview_hash=prev_reflected["preview_hash"], confirm=True)
    assert conf_reflected["success"] is True and conf_reflected["effect"]["state"] == "applied"
    assert st_pre.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2500")

    # 6. Explicit external_action="apply_delta" control continues to work cleanly -> 2500
    _d4, st4, _es4, svc4 = _clone("f38_explicit_apply_delta")
    prev4 = svc4.preview(v1["effect_id"], external_action="apply_delta")
    assert prev4["targets"][0]["quantity"] == 2500.0
    conf4 = svc4.confirm(
        v1["effect_id"],
        preview_hash=prev4["preview_hash"],
        confirm=True,
        external_action="apply_delta",
    )
    assert conf4["success"] is True and conf4["effect"]["state"] == "applied"
    assert st4.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("2500")

    # 7. Sibling check: tampering source_json.deleted=True on active effect cannot skip verification during scan
    d5, st5, _es5, svc5 = _clone("f38_tamper_deleted_flag")
    assert st5.delete_cash_flow_by_record_id(flow.record_id) is True
    conn5 = sqlite3.connect(d5 / "cash_flow_effects.sqlite3")
    try:
        raw5 = conn5.execute(
            "SELECT source_json FROM cash_flow_effects WHERE effect_id = ?",
            (v1["effect_id"],),
        ).fetchone()[0]
        p5 = json.loads(raw5)
        p5["deleted"] = True
        conn5.execute(
            "UPDATE cash_flow_effects SET source_json = ? WHERE effect_id = ?",
            (json.dumps(p5, ensure_ascii=False, sort_keys=True, separators=(",", ":")), v1["effect_id"]),
        )
        conn5.commit()
    finally:
        conn5.close()
    with pytest.raises(ValueError, match="source_hash mismatch"):
        svc5.scan(account="lx", enqueue_receipts=False)


def test_finding_39_column_nocase_with_binary_pk_rejected_across_recovery(tmp_path):
    """Finding 39: Column-level COLLATE NOCASE with PK COLLATE BINARY is rejected by backup & restore across all 3 DBs."""
    import hashlib
    import shutil

    def _rebuild_mixed_inbox(op_db: Path, col_decl: str, pk_decl: str) -> None:
        conn = sqlite3.connect(op_db)
        try:
            conn.executescript(
                f"""
                PRAGMA foreign_keys = OFF;
                BEGIN IMMEDIATE;
                DROP TABLE futu_refresh_inbox;
                CREATE TABLE futu_refresh_inbox (
                    account TEXT NOT NULL,
                    request_id {col_decl} NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending', 'running', 'completed')),
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT NOT NULL,
                    result_json TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY({pk_decl})
                );
                CREATE INDEX idx_futu_refresh_due
                ON futu_refresh_inbox(state, next_attempt_at);
                COMMIT;
                PRAGMA foreign_keys = ON;
                """
            )
        finally:
            conn.close()

    def _rehash_bundle(bundle_dir: Path, filename: str) -> str:
        manifest_path = bundle_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        file_path = bundle_dir / filename
        manifest["files"][filename]["sha256"] = hashlib.sha256(file_path.read_bytes()).hexdigest()
        manifest["files"][filename]["size_bytes"] = file_path.stat().st_size
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return hashlib.sha256(manifest_path.read_bytes()).hexdigest()

    # 1. Mixed collation (column NOCASE, PK BINARY) on futu_refresh_inbox -> PK index reports BINARY, yet backup rejects
    mixed_dir = tmp_path / "f39_mixed_runtime"
    _seed_full_runtime_dir(mixed_dir)
    _rebuild_mixed_inbox(
        mixed_dir / "pm_operation_state.sqlite3",
        "TEXT COLLATE NOCASE",
        "account, request_id COLLATE BINARY",
    )
    # Confirm PK index_xinfo indeed sees BINARY on both key columns (the exact bypass vector)
    chk = sqlite3.connect(mixed_dir / "pm_operation_state.sqlite3")
    try:
        pk_idx = [
            row[1]
            for row in chk.execute("PRAGMA index_list('futu_refresh_inbox')").fetchall()
            if int(row[2]) == 1
        ][0]
        idx_colls = [
            (row[2], str(row[4]).upper())
            for row in chk.execute(f"PRAGMA index_xinfo('{pk_idx}')").fetchall()
            if int(row[5]) == 1
        ]
        assert idx_colls == [("account", "BINARY"), ("request_id", "BINARY")]
    finally:
        chk.close()

    with pytest.raises(RecoveryVerificationError) as exc_bak:
        backup_consistent_recovery(out_dir=tmp_path / "f39_bak_mixed", data_dir=mixed_dir)
    assert exc_bak.value.code == "INTEGRITY_CHECK_FAILED"
    assert "column collation mismatch" in str(exc_bak.value)

    # 2. Tamper clean backup bundle with mixed collation + recomputed manifest -> restore ALSO rejects
    clean_dir = tmp_path / "f39_clean_runtime"
    _seed_full_runtime_dir(clean_dir)
    clean_bak = tmp_path / "f39_clean_bak"
    bak_ok = backup_consistent_recovery(out_dir=clean_bak, data_dir=clean_dir)
    assert bak_ok["success"] is True

    tampered_bak = tmp_path / "f39_tampered_bak"
    shutil.copytree(clean_bak, tampered_bak)
    _rebuild_mixed_inbox(
        tampered_bak / "pm_operation_state.sqlite3",
        "TEXT COLLATE NOCASE",
        "account, request_id COLLATE BINARY",
    )
    rehashed_sha = _rehash_bundle(tampered_bak, "pm_operation_state.sqlite3")
    with pytest.raises(RecoveryVerificationError) as exc_res:
        restore_consistent_recovery(
            from_dir=tampered_bak,
            target_data_dir=tmp_path / "f39_restored_rejected",
            expected_manifest_sha256=rehashed_sha,
            verify_only=False,
            confirm=True,
        )
    assert exc_res.value.code == "INTEGRITY_CHECK_FAILED"
    assert "column collation mismatch" in str(exc_res.value)

    # 3. Cross-DB sibling check: mixed column NOCASE + PK BINARY on cash_flow_effects.effect_meta rejected
    eff_mixed_bak = tmp_path / "f39_eff_mixed_bak"
    shutil.copytree(clean_bak, eff_mixed_bak)
    econn = sqlite3.connect(eff_mixed_bak / "cash_flow_effects.sqlite3")
    try:
        rows = econn.execute("SELECT key, value, updated_at FROM effect_meta").fetchall()
        econn.executescript(
            """
            DROP TABLE effect_meta;
            CREATE TABLE effect_meta (
                key TEXT COLLATE NOCASE NOT NULL,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(key COLLATE BINARY)
            );
            """
        )
        econn.executemany("INSERT INTO effect_meta(key, value, updated_at) VALUES (?, ?, ?)", rows)
        econn.commit()
    finally:
        econn.close()
    eff_sha = _rehash_bundle(eff_mixed_bak, "cash_flow_effects.sqlite3")
    with pytest.raises(RecoveryVerificationError) as exc_eff:
        restore_consistent_recovery(
            from_dir=eff_mixed_bak,
            target_data_dir=tmp_path / "f39_restored_eff_rejected",
            expected_manifest_sha256=eff_sha,
            verify_only=False,
            confirm=True,
        )
    assert exc_eff.value.code == "INTEGRITY_CHECK_FAILED"
    assert "column collation mismatch" in str(exc_eff.value)

    # 4. Cross-DB sibling check: mixed column NOCASE + PK BINARY on portfolio.sqlite3.db_meta rejected
    port_mixed_bak = tmp_path / "f39_port_mixed_bak"
    shutil.copytree(clean_bak, port_mixed_bak)
    pconn = sqlite3.connect(port_mixed_bak / "portfolio.sqlite3")
    try:
        rows = pconn.execute("SELECT key, value, updated_at_utc FROM db_meta").fetchall()
        pconn.executescript(
            """
            DROP TABLE db_meta;
            CREATE TABLE db_meta (
                key TEXT COLLATE NOCASE NOT NULL CHECK(length(trim(key)) > 0),
                value TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL,
                PRIMARY KEY(key COLLATE BINARY)
            );
            """
        )
        pconn.executemany("INSERT INTO db_meta(key, value, updated_at_utc) VALUES (?, ?, ?)", rows)
        pconn.commit()
    finally:
        pconn.close()
    port_sha = _rehash_bundle(port_mixed_bak, "portfolio.sqlite3")
    with pytest.raises(RecoveryVerificationError) as exc_port:
        restore_consistent_recovery(
            from_dir=port_mixed_bak,
            target_data_dir=tmp_path / "f39_restored_port_rejected",
            expected_manifest_sha256=port_sha,
            verify_only=False,
            confirm=True,
        )
    assert exc_port.value.code == "INTEGRITY_CHECK_FAILED"
    assert "column collation mismatch" in str(exc_port.value)

    # 5. Positive control: equivalent explicit BINARY passes and settling JobA leaves Joba untouched (pending)
    equiv_dir = tmp_path / "f39_equiv_runtime"
    _seed_full_runtime_dir(equiv_dir)
    _rebuild_mixed_inbox(
        equiv_dir / "pm_operation_state.sqlite3",
        "TEXT COLLATE BINARY",
        "account, request_id COLLATE BINARY",
    )
    equiv_bak = tmp_path / "f39_equiv_bak"
    bak_equiv = backup_consistent_recovery(out_dir=equiv_bak, data_dir=equiv_dir)
    assert bak_equiv["success"] is True

    restored_equiv = tmp_path / "f39_restored_equiv"
    res_equiv = restore_consistent_recovery(
        from_dir=equiv_bak,
        target_data_dir=restored_equiv,
        expected_manifest_sha256=bak_equiv["manifest_sha256"],
        verify_only=False,
        confirm=True,
    )
    assert res_equiv["applied"] is True
    op_equiv = OperationStateStore(db_path=restored_equiv / "pm_operation_state.sqlite3")
    op_equiv.accept_futu_refresh(account="lx", request_id="JobA")
    op_equiv.accept_futu_refresh(account="lx", request_id="Joba")
    claimed = op_equiv.claim_futu_refresh()
    assert claimed is not None and claimed["request_id"] == "JobA"
    op_equiv.settle_futu_refresh(account="lx", request_id="JobA", result={"success": True})
    assert op_equiv.get_futu_refresh(account="lx", request_id="JobA")["state"] == "completed"
    assert op_equiv.get_futu_refresh(account="lx", request_id="Joba")["state"] == "pending"
    claimed_second = op_equiv.claim_futu_refresh()
    assert claimed_second is not None and claimed_second["request_id"] == "Joba"


def test_finding_41_high_precision_fx_rate_cash_flow_scan_and_confirm(tmp_path, monkeypatch):
    """Finding 41: High-precision Decimal FX rate passes scan/preview/confirm without float projection mismatch."""
    from src.app.cash_flow_effect_service import CashFlowEffectService
    from src.app.nav_finality import NavWriteContext
    from src.models import NAVHistory

    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    monkeypatch.setattr(config, "_cached_config", None)
    fixed_calendar = _offline_feb9_calendar()

    data_dir = tmp_path / "f41_runtime"
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 2, 9),
            account="lx",
            total_value=2000.0,
            cash_value=2000.0,
            stock_value=0.0,
            fund_value=0.0,
            shares=2000.0,
            nav=1.0,
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="test_seed",
                    nav_date=date(2026, 2, 9),
                ).to_details()
            },
        )
    )
    storage.upsert_holding(
        Holding(
            asset_id="USD-CASH",
            asset_name="美元现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=Decimal("50.00"),
            currency="USD",
        )
    )

    high_prec_rate = Decimal("7.123449999999999999")
    # 100 * 7.123449999999999999 = 712.3449999999999999 -> rounds to 712.34
    # float(high_prec_rate) = 7.12345 -> 100 * 7.12345 = 712.345 -> would wrongly round to 712.35!
    flow_usd = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 10),
            account="lx",
            broker="IBKR",
            amount=Decimal("100.00"),
            currency="USD",
            exchange_rate=high_prec_rate,
            cny_amount=Decimal("712.34"),
            source="manual",
        )
    )
    # Also add a standard CNY flow to confirm canonical "1.0" digest compatibility
    flow_cny = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 10),
            account="lx",
            broker="IBKR",
            amount=Decimal("500.00"),
            currency="CNY",
            source="manual",
        )
    )

    eff_store = CashFlowEffectStore(data_dir / "cash_flow_effects.sqlite3")
    service = CashFlowEffectService(storage=storage, store=eff_store, calendar=fixed_calendar)
    scan_res = service.scan(account="lx", enqueue_receipts=False)
    assert scan_res["blocked"] == 0

    v1_usd = eff_store.get_latest_for_record(flow_usd.record_id)
    assert v1_usd is not None
    assert v1_usd["state"] == "pending"
    assert v1_usd["source"]["exchange_rate"] == "7.123449999999999999"
    assert v1_usd["source"]["cny_amount"] == "712.34"
    assert service._valid_effect_source(v1_usd["source"]) is True

    v1_cny = eff_store.get_latest_for_record(flow_cny.record_id)
    assert v1_cny is not None
    assert v1_cny["state"] == "pending"
    assert v1_cny["source"]["exchange_rate"] == "1.0"

    # Preview and confirm succeed using exact raw facts on re-read
    prev = service.preview(v1_usd["effect_id"], external_action="apply_delta")
    assert prev["targets"][0]["quantity"] == 150.0
    conf = service.confirm(
        v1_usd["effect_id"],
        preview_hash=prev["preview_hash"],
        confirm=True,
        external_action="apply_delta",
    )
    assert conf["success"] is True and conf["effect"]["state"] == "applied"
    assert storage.get_holding_fresh("USD-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("150")

    # Negative control: real mismatch in SQLite cash_flow row (1424.70 vs 1424.69) is still blocked
    bad_flow = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 10),
            account="lx",
            broker="IBKR",
            amount=Decimal("200.00"),
            currency="USD",
            exchange_rate=high_prec_rate,
            cny_amount=Decimal("1424.69"),
            source="manual",
            remark="real-mismatch-target",
        )
    )
    conn = sqlite3.connect(data_dir / "portfolio.sqlite3")
    try:
        conn.execute(
            "UPDATE cash_flow SET cny_amount = '1424.70' WHERE record_id = ?",
            (bad_flow.record_id,),
        )
        conn.commit()
    finally:
        conn.close()
    scan_bad = service.scan(account="lx", enqueue_receipts=False)
    assert scan_bad["blocked"] == 1
    v_bad = eff_store.get_latest_for_record(bad_flow.record_id)
    assert v_bad is not None and v_bad["state"] == "blocked"
    assert "cny_amount:CNY_AMOUNT_MISMATCH" in str(v_bad.get("last_error") or "")
