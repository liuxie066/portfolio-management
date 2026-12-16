"""Offline unit & integration tests for CashFlowApiService, Step A/B/C, applying protection, SQLite recover & legacy Feishu resolution."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import io
import json
from contextlib import redirect_stdout
import pytest

from src import config
from src.app.cash_flow_api_service import CashFlowApiError, CashFlowApiService
from src.app.cash_flow_effect_service import (
    CashFlowEffectConflictError,
    CashFlowEffectService,
)
from src.app.cash_flow_effect_store import (
    CashFlowEffectStore,
    compute_effect_source_hash,
)
from src.app.compensation_service import CompensationService
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.nav_finality import NavWriteContext
from src.app.operation_state_store import OperationStateStore
from src.domain.broker_policy import BrokerPolicyError
from src.domain.cash_flow_contracts import ManualCashFlowFacts, RawCashFlowRecord
from src.maintenance.sqlite_migration import _parse_and_audit_tables
from src.models import AssetClass, AssetType, CashFlow, Holding, NAVHistory
from src.storage.sqlite import SqliteStorage


class _OfflineCalendar:
    def default_nav_date(self, run_date=None):
        return date(2026, 7, 25)

    def previous_business_day(self, *, before: date):
        return date(2026, 7, 25)

    def is_business_day(self, value: date) -> bool:
        return True

    def explain(self, value: date) -> dict:
        return {"business_day": True, "date": value.isoformat()}


def _isolated_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            "2026-07-01"
            if key == "cash_flow.effects.cutover_date"
            else (
                str(data_dir)
                if key == "data.dir"
                else ({} if key == "futu.profiles" else default)
            )
        ),
    )
    storage = SqliteStorage(
        db_path=data_dir / "portfolio.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.accounts.create_account(account_id="sy", display_name="SY")
    for acc in ("lx", "sy"):
        storage.write_nav_record(
            NAVHistory(
                date=date(2026, 7, 25),
                account=acc,
                total_value=1000.0,
                shares=1000.0,
                nav=1.0,
                details={
                    "finality": NavWriteContext(
                        status="final",
                        writer="daily-nav-job",
                        write_reason="canonical_daily_nav_job",
                        nav_date=date(2026, 7, 25),
                        valuation_as_of="2026-07-25T16:00:00+08:00",
                        run_id=f"run-{acc}",
                    ).to_details()
                },
            )
        )
    op_store = OperationStateStore(
        db_path=data_dir / "pm_operation_state.sqlite3",
        data_dir=data_dir,
    )
    eff_store = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir / "cash_flow_effects.sqlite3",
    )
    comp = CompensationService(
        storage=storage,
        queue_file=data_dir / "compensation_tasks.jsonl",
    )
    evidence = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    eff_service = CashFlowEffectService(
        storage=storage,
        store=eff_store,
        calendar=_OfflineCalendar(),
        compensation=comp,
    )
    api = CashFlowApiService(
        storage=storage,
        operation_store=op_store,
        effect_store=eff_store,
        effect_service=eff_service,
        evidence_store=evidence,
    )
    return {
        "data_dir": data_dir,
        "storage": storage,
        "op_store": op_store,
        "eff_store": eff_store,
        "comp": comp,
        "evidence": evidence,
        "eff_service": eff_service,
        "api": api,
    }


def _file_snapshot(paths):
    snap = {}
    for p in paths:
        if p.exists():
            snap[str(p)] = p.read_bytes()
        else:
            snap[str(p)] = None
    return snap


# ========== 1. Managed Futu cash-flow lifecycle + non-canonical alias rejection ==========


def test_managed_futu_cash_flow_full_lifecycle_and_alias_rejection(tmp_path, monkeypatch):
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    evidence = env["evidence"]
    api = env["api"]

    # Unmanaged account rejects "富途" and aliases
    for name in ("富途", "Futu", "Ｆｕｔｕ"):
        with pytest.raises(BrokerPolicyError) as exc:
            api.create_cash_flow(
                account="lx",
                broker=name,
                flow_date="2026-07-26",
                amount="100.00",
                currency="CNY",
                dry_run=True,
            )
        assert exc.value.code == "AMBIGUOUS_FUTU_BROKER_ALIAS"
        assert exc.value.status_code == 409

    # Mark lx as Futu-managed with verified cash sync
    evidence.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-1",
            "cash_read_started_at": "2026-07-26T10:00:00+08:00",
            "observed_at_utc": "2026-07-26T02:00:05Z",
        },
    )
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="500.00",
        currency="CNY",
        data_source="futu_sync",
    )

    # Managed account rejects non-canonical Futu aliases with 422 NON_CANONICAL_FUTU_BROKER
    for bad in ("Futu", "Ｆｕｔｕ", "Moomoo", "ＭＯＯＭＯＯ", "富 途"):
        with pytest.raises(BrokerPolicyError) as exc:
            api.create_cash_flow(
                account="lx",
                broker=bad,
                flow_date="2026-07-26",
                amount="100.00",
                currency="CNY",
                dry_run=True,
            )
        assert exc.value.code == "NON_CANONICAL_FUTU_BROKER"
        assert exc.value.status_code == 422

    # Managed account ALLOWS canonical "富途" (even with surrounding whitespace trimmed on write)
    created = api.create_cash_flow(
        account="lx",
        broker=" 富途 ",
        flow_date="2026-07-26",
        amount="100.00",
        currency="CNY",
        client_request_id="req-futu-1",
        dry_run=False,
        confirm=True,
    )
    assert created["applied"] is True
    assert created["managed_futu"] is True
    assert created["discovery_status"] == "discovered"
    effect_id = created["effect"]["effect_id"]

    # Preview without futu_posting is rejected
    with pytest.raises(ValueError, match="broker posting reference"):
        api.preview_effect(effect_id)

    # Preview with naive posted_at is rejected
    with pytest.raises(ValueError, match="timezone"):
        api.preview_effect(
            effect_id,
            futu_posting={"reference": "ft-ref-1", "posted_at": "2026-07-26T09:00:00"},
        )

    # Preview & confirm with valid tz-aware futu_posting -> record_only with ZERO main-DB holding write!
    seq_before_confirm = storage.get_write_seq()
    posting = {"reference": "ft-ref-1", "posted_at": "2026-07-26T09:30:00+08:00"}
    preview = api.preview_effect(effect_id, futu_posting=posting)
    assert preview["mode"] == "record_only"
    assert preview["targets"] == []

    confirmed = api.confirm_effect(
        effect_id,
        preview_hash=preview["preview_hash"],
        confirm=True,
        futu_posting=posting,
    )
    assert confirmed["effect"]["state"] == "record_only"
    assert confirmed["idempotent_replay"] is False
    assert storage.get_write_seq() == seq_before_confirm
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="富途", asset_id="CNY-CASH")["quantity"] == Decimal("500")

    # Terminal idempotent replay succeeds with matching hash & posting; mismatch -> 409 EFFECT_ALREADY_FINALIZED
    replayed = api.confirm_effect(
        effect_id,
        preview_hash=preview["preview_hash"],
        confirm=True,
        futu_posting=posting,
    )
    assert replayed["idempotent_replay"] is True
    with pytest.raises(CashFlowEffectConflictError) as fin_err:
        api.confirm_effect(
            effect_id,
            preview_hash="0" * 64,
            confirm=True,
            futu_posting=posting,
        )
    assert fin_err.value.code == "EFFECT_ALREADY_FINALIZED"
    assert fin_err.value.status_code == 409


# ========== 2. Step A wide-scope whitespace/full-width/tab & stale-key duplicate defense ==========


@pytest.mark.parametrize("raw_broker", [" IBKR ", "\u3000IBKR\u3000", "\tIBKR\t"])
def test_step_a_wide_scope_blocks_whitespace_pending_duplicate_and_om_sees_single_row(
    tmp_path, monkeypatch, raw_broker
):
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    api = env["api"]

    # Insert historical pending row with NULL dedup_key and whitespace-padded broker
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow(
                record_id, flow_date, account, broker, amount, currency,
                flow_type, exchange_rate, cny_amount, dedup_key, source,
                remark, client_request_id, request_digest,
                source_updated_at, created_at_utc, updated_at_utc, imported_at_utc
            ) VALUES (
                'cf_legacy_pending', '2026-07-26', 'lx', ?, '-50.00', 'CNY',
                NULL, NULL, NULL, NULL, NULL,
                NULL, NULL, NULL, NULL, '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z', NULL
            )
            """,
            (raw_broker,),
        )

    with pytest.raises(CashFlowApiError) as exc:
        api.create_cash_flow(
            account="lx",
            broker="IBKR",
            flow_date="2026-07-26",
            amount="-50.00",
            currency="CNY",
            client_request_id="req-dup-pending",
            dry_run=False,
            confirm=True,
        )
    assert exc.value.code == "CASH_FLOW_PENDING_DUPLICATE"
    assert exc.value.status_code == 409
    assert exc.value.details["record_id"] == "cf_legacy_pending"

    # Old row untouched & OM sees strictly 1 row
    all_rows = storage.get_raw_cash_flows(account="lx")
    assert len(all_rows) == 1
    assert all_rows[0].record_id == "cf_legacy_pending"
    assert all_rows[0].raw_fields["dedup_key"] is None


def test_step_a_blocks_stale_non_null_dedup_key_and_enforces_request_id_conflicts(tmp_path, monkeypatch):
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    api = env["api"]

    # Existing row whose stored dedup_key is stale (differs from recomputed expected_dedup_key)
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow(
                record_id, flow_date, account, broker, amount, currency,
                flow_type, exchange_rate, cny_amount, dedup_key, source,
                remark, client_request_id, request_digest,
                source_updated_at, created_at_utc, updated_at_utc, imported_at_utc
            ) VALUES (
                'cf_stale_key', '2026-07-26', 'lx', 'IBKR', '200.00', 'CNY',
                'DEPOSIT', '1', '200', 'stale_old_key_xyz', 'manual',
                NULL, NULL, NULL, NULL, '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z', NULL
            )
            """
        )

    with pytest.raises(CashFlowApiError) as stale_err:
        api.create_cash_flow(
            account="lx",
            broker="IBKR",
            flow_date="2026-07-26",
            amount="200.00",
            currency="CNY",
            client_request_id="req-stale-hit",
            dry_run=False,
            confirm=True,
        )
    assert stale_err.value.code == "CASH_FLOW_STALE_DEDUP_CONFLICT"
    assert stale_err.value.status_code == 409

    # Create fresh row, then test same client_request_id replay vs payload conflict
    res1 = api.create_cash_flow(
        account="lx",
        broker="IBKR",
        flow_date="2026-07-26",
        amount="300.00",
        currency="CNY",
        client_request_id="req-idem-1",
        dry_run=False,
        confirm=True,
    )
    assert res1["replayed"] is False

    res2 = api.create_cash_flow(
        account="lx",
        broker="IBKR",
        flow_date="2026-07-26",
        amount="300.00",
        currency="CNY",
        client_request_id="req-idem-1",
        dry_run=False,
        confirm=True,
    )
    assert res2["replayed"] is True
    assert res2["record_id"] == res1["record_id"]

    with pytest.raises(CashFlowApiError) as conflict_err:
        api.create_cash_flow(
            account="lx",
            broker="IBKR",
            flow_date="2026-07-26",
            amount="301.00",
            currency="CNY",
            client_request_id="req-idem-1",
            dry_run=False,
            confirm=True,
        )
    assert conflict_err.value.code == "CASH_FLOW_REQUEST_ID_CONFLICT"
    assert conflict_err.value.status_code == 409


# ========== 3. Step B drift interception (7.2 -> 7.1) & atomic FX conflict ==========


def test_step_b_drift_interception_zero_op_db_write_and_explicit_fx_confirm(tmp_path, monkeypatch):
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    op_store = env["op_store"]

    def _mutate_rate_between_step_a_and_b(record_id: str, replayed: bool) -> None:
        if not replayed:
            # Simulate manual reconcile changing exchange_rate 7.2 -> 7.1 before Step B runs
            with storage.connection_manager.write_transaction() as conn:
                conn.execute(
                    "UPDATE cash_flow SET exchange_rate = '7.1', cny_amount = '710' WHERE record_id = ?",
                    (record_id,),
                )

    api = CashFlowApiService(
        storage=storage,
        operation_store=op_store,
        effect_store=env["eff_store"],
        effect_service=env["eff_service"],
        evidence_store=env["evidence"],
        after_step_a_hook=_mutate_rate_between_step_a_and_b,
    )

    # Delayed Step B detects 7.2 -> 7.1 drift and refuses with 409 CASH_FLOW_ROW_DRIFTED (ZERO op DB write!)
    with pytest.raises(CashFlowApiError) as drift_err:
        api.create_cash_flow(
            account="lx",
            broker="IBKR",
            flow_date="2026-07-26",
            amount="100.00",
            currency="USD",
            exchange_rate="7.2",
            rate_date="2026-07-26",
            rate_source="boc:midrate",
            exchange_rate_evidence_type="provider",
            client_request_id="req-usd-drift",
            dry_run=False,
            confirm=True,
        )
    assert drift_err.value.code == "CASH_FLOW_ROW_DRIFTED"
    assert drift_err.value.status_code == 409
    rid = drift_err.value.details["record_id"]
    assert op_store.latest_fx_confirmation(rid) is None

    # Same client_request_id replay ALSO detects drift and writes ZERO rows to op DB!
    with pytest.raises(CashFlowApiError) as replay_drift_err:
        api.create_cash_flow(
            account="lx",
            broker="IBKR",
            flow_date="2026-07-26",
            amount="100.00",
            currency="USD",
            exchange_rate="7.2",
            rate_date="2026-07-26",
            rate_source="boc:midrate",
            exchange_rate_evidence_type="provider",
            client_request_id="req-usd-drift",
            dry_run=False,
            confirm=True,
        )
    assert replay_drift_err.value.code == "CASH_FLOW_ROW_DRIFTED"
    assert op_store.latest_fx_confirmation(rid) is None

    # Explicit confirm_fx with live rate 7.1 succeeds!
    fx_ok = api.confirm_fx(
        rid,
        exchange_rate="7.1",
        rate_date="2026-07-26",
        rate_source="bank:wire-slip-1",
        exchange_rate_evidence_type="manual_supplement",
        dry_run=False,
        confirm=True,
    )
    assert fx_ok["applied"] is True
    assert fx_ok["fx_confirmation"]["status"] == "recorded"

    # Interleaving manual confirm_fx with DIFFERENT source returns 409 FX_CONFIRMATION_CONFLICT!
    with pytest.raises(CashFlowApiError) as fx_conflict:
        api.confirm_fx(
            rid,
            exchange_rate="7.1",
            rate_date="2026-07-26",
            rate_source="other:source-2",
            exchange_rate_evidence_type="manual_supplement",
            dry_run=False,
            confirm=True,
        )
    assert fx_conflict.value.code == "FX_CONFIRMATION_CONFLICT"
    assert fx_conflict.value.status_code == 409
    # Original confirmation preserved untouched
    assert op_store.latest_fx_confirmation(rid)["exchange_rate_source"] == "bank:wire-slip-1"


# ========== 4. Step C transient failure -> 202 pending_scan & discover_cash_flow ==========


def test_step_c_transient_scan_failure_returns_202_and_recovers_via_discover(tmp_path, monkeypatch):
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    api = env["api"]
    eff_service = env["eff_service"]

    original_scan = eff_service.scan
    def _failing_scan(*args, **kwargs):
        raise RuntimeError("temporary scanner lock timeout")

    monkeypatch.setattr(eff_service, "scan", _failing_scan)
    res = api.create_cash_flow(
        account="lx",
        broker="IBKR",
        flow_date="2026-07-26",
        amount="80.00",
        currency="CNY",
        client_request_id="req-step-c",
        dry_run=False,
        confirm=True,
    )
    assert res["status_code"] == 202
    assert res["discovery_status"] == "pending_scan"
    assert res["effect"] is None

    # Recover via discover_cash_flow -> writes ONLY cash_flow_effects.sqlite3, ZERO main-DB writes!
    monkeypatch.setattr(eff_service, "scan", original_scan)
    seq_before = storage.get_write_seq()
    disc = api.discover_cash_flow(res["record_id"])
    assert disc["discovery_status"] == "discovered"
    assert disc["effect"] is not None
    assert storage.get_write_seq() == seq_before


# ========== 5. Compound cross-broker correction (Manual B -> Futu) & 4-state posting claim ==========


def test_compound_cross_broker_correction_and_four_state_futu_posting_claim(tmp_path, monkeypatch):
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    evidence = env["evidence"]
    eff_service = env["eff_service"]
    eff_store = env["eff_store"]
    api = env["api"]

    evidence.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-2",
            "cash_read_started_at": "2026-07-26T10:00:00+08:00",
            "observed_at_utc": "2026-07-26T02:00:05Z",
        },
    )
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="500.00",
        currency="CNY",
        data_source="futu_sync",
    )
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
        data_source="manual",
    )

    # 1) Create cash flow on Manual broker "华泰" and apply it (+40 -> 140)
    cf1 = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-compound-1",
        dry_run=False,
        confirm=True,
    )
    p1 = api.preview_effect(cf1["effect"]["effect_id"], external_action="apply_delta")
    api.confirm_effect(
        cf1["effect"]["effect_id"],
        preview_hash=p1["preview_hash"],
        confirm=True,
        external_action="apply_delta",
    )
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="华泰", asset_id="CNY-CASH")["quantity"] == Decimal("140")

    # 2) Correct broker from "华泰" -> "富途" (cross-broker compound correction!)
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            "UPDATE cash_flow SET broker = '富途', dedup_key = 'recomputed_after_broker_fix' WHERE record_id = ?",
            (cf1["record_id"],),
        )
    storage.reconcile_cash_flows(record_id=cf1["record_id"], dry_run=False)
    eff_service.scan()
    compound_eff = eff_store.get_latest_for_record(cf1["record_id"], effect_kind="cash_flow")
    assert compound_eff["version"] == 2

    posting = {"reference": "ft-compound-ref-1", "posted_at": "2026-07-26T09:15:00+08:00"}
    # Compound correction MUST require BOTH futu_posting AND external_action
    with pytest.raises(ValueError, match="broker posting reference"):
        api.preview_effect(compound_eff["effect_id"], external_action="apply_delta")
    with pytest.raises(ValueError, match="external_action"):
        api.preview_effect(compound_eff["effect_id"], futu_posting=posting)

    p_comp = api.preview_effect(
        compound_eff["effect_id"],
        external_action="apply_delta",
        futu_posting=posting,
    )
    assert p_comp["compound_cross_broker"] is True
    assert len(p_comp["targets"]) == 1
    assert p_comp["targets"][0]["broker"] == "华泰"
    assert p_comp["targets"][0]["quantity"] == 100.0  # Reverses +40 on 华泰; Futu gets ZERO delta!

    # Simulate crash AFTER SQLite atomic commit (during confirm_fingerprint) so compound_eff stays in `applying`
    real_confirm_fp = eff_store.confirm_fingerprint
    def _crash_after_commit(*args, **kwargs):
        raise RuntimeError("simulated crash after SQLite commit")

    monkeypatch.setattr(eff_store, "confirm_fingerprint", _crash_after_commit)
    with pytest.raises(RuntimeError, match="simulated crash after SQLite commit"):
        api.confirm_effect(
            compound_eff["effect_id"],
            preview_hash=p_comp["preview_hash"],
            confirm=True,
            external_action="apply_delta",
            futu_posting=posting,
        )
    monkeypatch.setattr(eff_store, "confirm_fingerprint", real_confirm_fp)

    stuck = eff_store.get_effect(compound_eff["effect_id"])
    assert stuck["state"] == "applying"
    # Main DB already reversed 华泰 -> 100, Futu stayed 500, and effect_apply_receipts bound futu_posting!
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="华泰", asset_id="CNY-CASH")["quantity"] == Decimal("100")
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="富途", asset_id="CNY-CASH")["quantity"] == Decimal("500")
    receipt = storage.holdings.get_effect_apply_receipt(compound_eff["effect_id"])
    assert receipt["futu_posting_account"] == "lx"
    assert receipt["futu_posting_reference"] == "ft-compound-ref-1"

    # Second Futu cash flow trying the SAME posting reference MUST be rejected 409 FUTU_POSTING_ALREADY_CLAIMED!
    cf2 = api.create_cash_flow(
        account="lx",
        broker="富途",
        flow_date="2026-07-26",
        amount="60.00",
        currency="CNY",
        client_request_id="req-futu-second",
        dry_run=False,
        confirm=True,
    )
    with pytest.raises(CashFlowEffectConflictError) as claim_err:
        api.preview_effect(cf2["effect"]["effect_id"], futu_posting=posting)
    assert claim_err.value.code == "FUTU_POSTING_ALREADY_CLAIMED"
    assert claim_err.value.status_code == 409

    # Original compound effect recovers deterministically ONCE to applied (zero secondary main-DB write!)
    seq_before_recover = storage.get_write_seq()
    rec_dry = api.recover_effect(compound_eff["effect_id"], dry_run=True, confirm=True)
    assert rec_dry["resolution"] == "finalize_applied"
    assert rec_dry["applied"] is False
    assert eff_store.get_effect(compound_eff["effect_id"])["state"] == "applying"

    rec_apply = api.recover_effect(compound_eff["effect_id"], dry_run=False, confirm=True)
    assert rec_apply["resolution"] == "finalize_applied"
    assert rec_apply["effect"]["state"] == "applied"
    assert storage.get_write_seq() == seq_before_recover


# ========== 6. SQLite recover: existing update, first-time insert, mixed group, & review-memo conflict handoff ==========


def test_sqlite_recover_first_insert_existing_update_mixed_and_review_memo_conflict_handoff(
    tmp_path, monkeypatch
):
    """Covers v7 §4.4.3(4), I02, AND plan-review-20261216-152944.md remaining risk:
    - Pure first-time insert (exists=False): before commit -> reset_stale; after commit -> finalize_applied;
      no receipt + independent same-identity/same-amount row (20/v1) -> compensation_required!
    - Mixed (update existing lx + first-time insert sy): no receipt + independent insert on sy (20/v1)
      -> compensation_required; NEITHER CompensationService.retry NOR CashFlowEffectService.retry NOR
      CashFlowEffectService.audit auto-finalizes or mutates lx!
    - All 3 recover branches in dry_run=True (including dry_run=True, confirm=True) perform ZERO writes
      across all 3 SQLite DBs and compensation_tasks.jsonl!
    """
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    comp = env["comp"]
    api = env["api"]

    # Case A: First-time insert (no existing CNY-CASH row on sy/华泰)
    cf_insert = api.create_cash_flow(
        account="sy",
        broker="华泰",
        flow_date="2026-07-26",
        amount="20.00",
        currency="CNY",
        client_request_id="req-first-insert",
        dry_run=False,
        confirm=True,
    )
    eff_id = cf_insert["effect"]["effect_id"]
    prev = api.preview_effect(eff_id, external_action="apply_delta")
    assert prev["storage_backend"] == "sqlite"
    assert prev["sqlite_preconditions"] == [{"exists": False, "record_id": None, "row_version": None}]

    # Put effect into `applying` BEFORE SQLite commit (no receipt, no row)
    eff_store.update_effect(
        eff_id,
        state="applying",
        fields={
            "confirmation_json": {
                "storage_backend": "sqlite",
                "sqlite_preconditions": prev["sqlite_preconditions"],
                "preview_hash": prev["preview_hash"],
                "external_action": "apply_delta",
            }
        },
        event_type="applying",
        expected_states={"previewed"},
    )

    # Preview / confirm on applying fail closed with ZERO writes
    with pytest.raises(CashFlowEffectConflictError) as prev_err:
        eff_service.preview(eff_id, external_action="apply_delta")
    assert prev_err.value.code == "EFFECT_APPLYING_IN_PROGRESS"

    # dry_run=True (including confirm=True) -> reset_stale_repreview with ZERO writes to all 3 DBs & JSONL
    watched = [
        env["data_dir"] / "portfolio.sqlite3",
        env["data_dir"] / "cash_flow_effects.sqlite3",
        env["data_dir"] / "pm_operation_state.sqlite3",
        env["data_dir"] / "compensation_tasks.jsonl",
    ]
    before_bytes = _file_snapshot(watched)
    dry_reset = eff_service.recover(eff_id, dry_run=True, confirm=True)
    assert dry_reset["resolution"] == "reset_stale_repreview"
    assert dry_reset["applied"] is False
    assert _file_snapshot(watched) == before_bytes

    # Now independently insert a same-identity, SAME-AMOUNT (20/v1) row without any receipt!
    storage.holdings.create_holding_decimal(
        account="sy",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="20.00",
        currency="CNY",
        record_id="independent_row_1",
        data_source="manual",
    )

    # dry_run=True (confirm=True) reports compensation_required with ZERO writes & ZERO JSONL append!
    before_conflict_bytes = _file_snapshot(watched)
    dry_conflict = eff_service.recover(eff_id, dry_run=True, confirm=True)
    assert dry_conflict["resolution"] == "compensation_required"
    assert dry_conflict["conflicts"][0]["kind"] == "concurrent_row_inserted_without_receipt"
    assert _file_snapshot(watched) == before_conflict_bytes

    # Confirm recover -> transitions to compensation_pending with non-auto-replayable conflict task
    applied_conflict = eff_service.recover(eff_id, dry_run=False, confirm=True)
    assert applied_conflict["resolution"] == "compensation_required"
    assert applied_conflict["effect"]["state"] == "compensation_pending"
    task_id = applied_conflict["task_id"]

    # CRITICAL REVIEW MEMO CHECK:
    # 1) CompensationService.retry MUST refuse!
    comp_retry = comp.retry(task_id, confirm=True)
    assert comp_retry["success"] is False
    assert comp_retry["supported"] is False

    # 2) CashFlowEffectService.retry MUST refuse & leave effect in compensation_pending!
    eff_retry = eff_service.retry(eff_id, confirm=True)
    assert eff_retry["success"] is False
    assert eff_store.get_effect(eff_id)["state"] == "compensation_pending"

    # 3) CashFlowEffectService.audit MUST NOT auto-finalize the effect!
    audit_res = eff_service.audit(account="sy")
    assert audit_res["finalized_compensations"] == []
    assert eff_store.get_effect(eff_id)["state"] == "compensation_pending"

    # Case B: Mixed group (update existing lx=120 -> 100 + first-time insert sy=20)
    # No receipt + independent same-amount row inserted on sy -> retry/audit MUST NOT mutate lx!
    lx_row = storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="120.00",
        currency="CNY",
        data_source="manual",
    )
    storage.holdings.delete_holding_by_record_id("independent_row_1")

    cf_mix = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="20.00",
        currency="CNY",
        client_request_id="req-mix-1",
        dry_run=False,
        confirm=True,
    )
    p_m1 = api.preview_effect(cf_mix["effect"]["effect_id"], external_action="apply_delta")
    api.confirm_effect(
        cf_mix["effect"]["effect_id"],
        preview_hash=p_m1["preview_hash"],
        confirm=True,
        external_action="apply_delta",
    )
    assert storage.holdings.get_holding_decimal_row(lx_row["record_id"])["quantity"] == Decimal("140")

    # Change account lx -> sy (creates mixed correction: update lx 140->120 + first-time insert sy 20!)
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            "UPDATE cash_flow SET account = 'sy', dedup_key = 'stale_to_reconcile' WHERE record_id = ?",
            (cf_mix["record_id"],),
        )
    storage.reconcile_cash_flows(record_id=cf_mix["record_id"], dry_run=False)
    eff_service.scan()
    mix_eff = eff_store.get_latest_for_record(cf_mix["record_id"], effect_kind="cash_flow")
    p_mix = api.preview_effect(mix_eff["effect_id"], external_action="apply_delta")
    assert len(p_mix["sqlite_preconditions"]) == 2
    assert any(p["exists"] is True for p in p_mix["sqlite_preconditions"])
    assert any(p["exists"] is False for p in p_mix["sqlite_preconditions"])

    # Put mixed effect in applying without receipt, then independently insert sy=20/v1
    eff_store.update_effect(
        mix_eff["effect_id"],
        state="applying",
        fields={
            "confirmation_json": {
                "storage_backend": "sqlite",
                "sqlite_preconditions": p_mix["sqlite_preconditions"],
                "preview_hash": p_mix["preview_hash"],
                "external_action": "apply_delta",
            }
        },
        event_type="applying",
        expected_states={"previewed"},
    )
    storage.holdings.create_holding_decimal(
        account="sy",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="20.00",
        currency="CNY",
        record_id="independent_sy_mix",
        data_source="manual",
    )

    rec_mix = eff_service.recover(mix_eff["effect_id"], dry_run=False, confirm=True)
    assert rec_mix["resolution"] == "compensation_required"
    mix_task_id = rec_mix["task_id"]

    # Retrying via either CompensationService or CashFlowEffectService MUST refuse & MUST NOT mutate lx!
    assert comp.retry(mix_task_id, confirm=True)["success"] is False
    assert eff_service.retry(mix_eff["effect_id"], confirm=True)["success"] is False
    assert eff_service.audit(account="lx")["finalized_compensations"] == []
    assert storage.holdings.get_holding_decimal_row(lx_row["record_id"])["quantity"] == Decimal("140")

    # Case C: Legacy applying effect lacking sqlite_preconditions rejected with LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY
    legacy_source = {
        "record_id": "cf_legacy_only",
        "account": "lx",
        "broker": "华泰",
        "currency": "CNY",
        "signed_amount": "10.00",
        "flow_date": "2026-07-26",
    }
    legacy_eff = eff_store.create_version(
        source=legacy_source,
        source_hash=compute_effect_source_hash(legacy_source),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        legacy_eff["effect_id"],
        state="applying",
        fields={
            "targets_json": [{"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": 150.0}],
            "confirmation_json": {"run_id": "legacy-feishu"},
        },
        event_type="applying",
        expected_states={"pending"},
    )
    with pytest.raises(CashFlowEffectConflictError) as leg_err:
        eff_service.recover(legacy_eff["effect_id"], dry_run=True)
    assert leg_err.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"
    assert leg_err.value.status_code == 409


# ========== 7. SQLite rejects non-cash_flow balance mutation & scan preserves applying ==========


def test_sqlite_rejects_non_cash_flow_balance_mutation_and_scan_preserves_applying(tmp_path, monkeypatch):
    env = _isolated_env(tmp_path, monkeypatch)
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    storage = env["storage"]

    storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
    )
    # External change effect on SQLite: restore forbidden, accept_current allowed
    ext_source = {
        "record_id": "holding:CNY-CASH|lx|华泰",
        "holding_identity": "CNY-CASH|lx|华泰",
        "account": "lx",
        "broker": "华泰",
        "currency": "CNY",
        "signed_amount": "0.00",
        "flow_date": "2026-07-26",
        "observed_amount": "100.00",
        "last_confirmed_amount": "80.00",
    }
    ext_eff = eff_store.create_version(
        source=ext_source,
        source_hash=compute_effect_source_hash(ext_source),
        state="pending",
        mode="apply",
        effect_kind="cash_holding_external_change",
    )
    with pytest.raises(CashFlowEffectConflictError) as non_cf_err:
        eff_service.preview(ext_eff["effect_id"], external_action="restore")
    assert non_cf_err.value.code == "UNSUPPORTED_NON_CASH_FLOW_BALANCE_MUTATION"
    assert non_cf_err.value.status_code == 409

    # Zero-write accept_current is permitted
    ok_prev = eff_service.preview(ext_eff["effect_id"], external_action="accept_current")
    assert ok_prev["mode"] == "record_only"
    assert ok_prev["targets"] == []

    # Broker reconciliation effect on SQLite: rejected
    rec_source = {
        "record_id": "futu-reconciliation:CNY-CASH|lx|富途",
        "account": "lx",
        "broker": "富途",
        "currency": "CNY",
        "signed_amount": "0.00",
        "flow_date": "2026-07-26",
        "observed_target": "200.00",
        "account_id": 12345,
        "profile_fingerprint": "fp-1",
        "observation_source": "futu-openapi",
    }
    rec_eff = eff_store.create_version(
        source=rec_source,
        source_hash=compute_effect_source_hash(rec_source),
        state="pending",
        mode="apply",
        effect_kind="broker_cash_reconciliation",
    )
    with pytest.raises(CashFlowEffectConflictError) as brk_err:
        eff_service.preview(rec_eff["effect_id"])
    assert brk_err.value.code == "UNSUPPORTED_NON_CASH_FLOW_BALANCE_MUTATION"

    # Put both in applying -> scan() and observe_futu_cash() MUST preserve applying & targets_json/preview_hash!
    eff_store.update_effect(
        ext_eff["effect_id"],
        state="applying",
        fields={"preview_hash": "a" * 64, "targets_json": [{"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "quantity": 80.0}]},
        event_type="applying",
        expected_states={"previewed"},
    )
    eff_store.update_effect(
        rec_eff["effect_id"],
        state="applying",
        fields={"preview_hash": "b" * 64, "targets_json": [{"account": "lx", "broker": "富途", "asset_id": "CNY-CASH", "quantity": 200.0}]},
        event_type="applying",
        expected_states={"blocked"},
    )
    eff_service.scan()
    eff_service.observe_futu_cash(
        account="lx",
        cash_by_currency={"CNY": 0.0},
        account_id=12345,
        profile_fingerprint="fp-1",
    )
    assert eff_store.get_effect(ext_eff["effect_id"])["state"] == "applying"
    assert eff_store.get_effect(ext_eff["effect_id"])["preview_hash"] == "a" * 64
    assert eff_store.get_effect(rec_eff["effect_id"])["state"] == "applying"
    assert eff_store.get_effect(rec_eff["effect_id"])["preview_hash"] == "b" * 64


# ========== 8. Legacy Feishu resolve-legacy-applying (single-target + multi-target + Phase 0 linkage) ==========


class _FakeLegacyFeishuStorage:
    backend_name = "feishu"

    def __init__(self, holdings: list[Holding], flows: list[CashFlow]):
        self._holdings = {(h.asset_id, h.account, h.broker): h for h in holdings}
        self._flows = list(flows)
        self.write_calls: list[tuple[str, str, str, float]] = []

    def get_holding_fresh(self, asset_id: str, account: str, broker: str):
        return self._holdings.get((asset_id, account, broker))

    def get_cash_holdings_fresh(self, account=None):
        return [h for h in self._holdings.values() if account is None or h.account == account]

    def get_raw_holdings(self, **_kwargs):
        return []

    def get_raw_cash_flows(self, **_kwargs):
        return [RawCashFlowRecord.from_cash_flow(f) for f in self._flows]

    def get_cash_flows(self, **_kwargs):
        return list(self._flows)

    def get_nav_history(self, *_args, **_kwargs):
        return []

    def list_holding_snapshots_raw_since(self, **_kwargs):
        return []

    def replace_holding(self, mutation_target):
        h = mutation_target.to_holding()
        if not h.record_id:
            h.record_id = f"rec_{h.account}_{h.asset_id}"
        self._holdings[(h.asset_id, h.account, h.broker)] = h
        self.write_calls.append((h.account, h.broker, h.asset_id, float(h.quantity)))
        return h


def _cash_h(account: str, qty: float, broker: str = "华泰") -> Holding:
    return Holding(
        record_id=f"rec_{account}_cash",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        account=account,
        broker=broker,
        quantity=qty,
        currency="CNY",
        asset_class=AssetClass.CASH,
        industry="现金",
    )


def test_legacy_feishu_resolve_single_and_multi_target_with_phase0_gate(tmp_path, monkeypatch):
    data_dir = tmp_path / "legacy_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: "2026-07-01" if key == "cash_flow.effects.cutover_date" else default,
    )

    eff_db = data_dir / "cash_flow_effects.sqlite3"
    eff_store = CashFlowEffectStore.initialize(cutover_date=date(2026, 7, 1), db_path=eff_db)
    comp_log = data_dir / "compensation_tasks.jsonl"

    # --- Part 1: Single-target legacy applying (130 -> 100) ---
    m1 = ManualCashFlowFacts.require(
        RawCashFlowRecord(
            record_id="cf_single",
            raw_fields={
                "flow_date": date(2026, 7, 26),
                "account": "lx",
                "broker": "华泰",
                "amount": Decimal("-30.00"),
                "currency": "CNY",
            },
            source="feishu",
        )
    )
    cf_single = CashFlow(
        record_id="cf_single",
        flow_date=date(2026, 7, 26),
        account="lx",
        broker="华泰",
        amount=-30.0,
        currency="CNY",
        flow_type=m1.expected_flow_type,
        exchange_rate=1.0,
        cny_amount=-30.0,
        dedup_key=m1.expected_dedup_key,
        source="manual",
    )
    m2 = ManualCashFlowFacts.require(
        RawCashFlowRecord(
            record_id="cf_multi",
            raw_fields={
                "flow_date": date(2026, 7, 26),
                "account": "sy",
                "broker": "华泰",
                "amount": Decimal("20.00"),
                "currency": "CNY",
            },
            source="feishu",
        )
    )
    cf_multi = CashFlow(
        record_id="cf_multi",
        flow_date=date(2026, 7, 26),
        account="sy",
        broker="华泰",
        amount=20.0,
        currency="CNY",
        flow_type=m2.expected_flow_type,
        exchange_rate=1.0,
        cny_amount=20.0,
        dedup_key=m2.expected_dedup_key,
        source="manual",
    )
    legacy_storage = _FakeLegacyFeishuStorage(
        holdings=[_cash_h("lx", 115.0)],
        flows=[cf_single, cf_multi],
    )
    comp = CompensationService(storage=legacy_storage, queue_file=comp_log)
    svc = CashFlowEffectService(
        storage=legacy_storage,
        store=eff_store,
        calendar=_OfflineCalendar(),
        compensation=comp,
    )

    src1 = svc.source_from_cash_flow(cf_single)
    e1 = eff_store.create_version(
        source=src1,
        source_hash=compute_effect_source_hash(src1),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        e1["effect_id"],
        state="applying",
        fields={
            "before_json": [{"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "130.00"}],
            "targets_json": [CompensationService.serialize_holding(_cash_h("lx", 100.0))],
        },
        event_type="applying",
        expected_states={"pending"},
    )

    # Third balance 115 -> NEITHER mark_applied NOR mark_stale allowed!
    dry_115 = svc.resolve_legacy_applying(
        e1["effect_id"],
        decision="mark_applied",
        reason="check 115",
        dry_run=True,
    )
    assert dry_115["allowed_decisions"] == ["mark_compensation_pending"]
    assert dry_115["decision_valid"] is False

    for forbidden in ("mark_applied", "mark_stale"):
        with pytest.raises(CashFlowEffectConflictError) as err:
            svc.resolve_legacy_applying(
                e1["effect_id"],
                decision=forbidden,
                reason="attempt invalid",
                observed_snapshot_digest=dry_115["observed_snapshot_digest"],
                dry_run=False,
                confirm=True,
            )
        assert err.value.code == "LEGACY_DECISION_EVIDENCE_MISMATCH"

    # Transfer to compensation_pending -> Phase 0 STILL BLOCKS!
    comp_res = svc.resolve_legacy_applying(
        e1["effect_id"],
        decision="mark_compensation_pending",
        reason="third balance 115 needs manual reconciliation",
        observed_snapshot_digest=dry_115["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    assert comp_res["effect"]["state"] == "compensation_pending"

    phase0_blocked = _parse_and_audit_tables(
        {
            "holdings": [],
            "cash_flow": [],
            "nav_history": [],
            "holdings_snapshot": [],
            "transactions": [],
        },
        effects_db_path=eff_db,
        compensation_log_paths=(comp_log,),
        data_dir=data_dir,
    )
    assert phase0_blocked["ok"] is False
    assert any(b["code"] == "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" for b in phase0_blocked["blockers"])

    # Finish e1 via retry (115 -> 100) so e1 becomes cleanly applied
    svc.retry(e1["effect_id"], confirm=True)
    assert eff_store.get_effect(e1["effect_id"])["state"] == "applied"
    assert legacy_storage.get_holding_fresh("CNY-CASH", "lx", "华泰").quantity == 100.0

    # --- Part 2: Multi-target cross-account (lx: 120->100, sy: 50->70) ---
    legacy_storage._holdings[("CNY-CASH", "lx", "华泰")] = _cash_h("lx", 100.0)
    legacy_storage._holdings[("CNY-CASH", "sy", "华泰")] = _cash_h("sy", 50.0)
    legacy_storage.write_calls.clear()

    src2 = svc.source_from_cash_flow(cf_multi)
    e2 = eff_store.create_version(
        source=src2,
        source_hash=compute_effect_source_hash(src2),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        e2["effect_id"],
        state="applying",
        fields={
            "before_json": [
                {"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "120.00"},
                {"account": "sy", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "50.00"},
            ],
            "targets_json": [
                CompensationService.serialize_holding(_cash_h("lx", 100.0)),
                CompensationService.serialize_holding(_cash_h("sy", 70.0)),
            ],
        },
        event_type="applying",
        expected_states={"pending"},
    )

    # Half-written (100, 50): mark_applied & mark_stale BOTH rejected!
    dry_half = svc.resolve_legacy_applying(
        e2["effect_id"],
        decision="mark_compensation_pending",
        reason="half-written cross-account",
        dry_run=True,
    )
    assert dry_half["allowed_decisions"] == ["mark_compensation_pending"]

    # If balance changes before confirm -> STALE_OBSERVED_SNAPSHOT!
    legacy_storage._holdings[("CNY-CASH", "sy", "华泰")] = _cash_h("sy", 55.0)
    with pytest.raises(CashFlowEffectConflictError) as stale_obs:
        svc.resolve_legacy_applying(
            e2["effect_id"],
            decision="mark_compensation_pending",
            reason="stale digest",
            observed_snapshot_digest=dry_half["observed_snapshot_digest"],
            dry_run=False,
            confirm=True,
        )
    assert stale_obs.value.code == "STALE_OBSERVED_SNAPSHOT"
    assert stale_obs.value.status_code == 409

    # Restore (100, 50), confirm mark_compensation_pending, then retry:
    # Compensation MUST skip already-reached lx (100) and ONLY write sy (50 -> 70)!
    legacy_storage._holdings[("CNY-CASH", "sy", "华泰")] = _cash_h("sy", 50.0)
    svc.resolve_legacy_applying(
        e2["effect_id"],
        decision="mark_compensation_pending",
        reason="finish sy only",
        observed_snapshot_digest=dry_half["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    retry_res = svc.retry(e2["effect_id"], confirm=True)
    assert retry_res["success"] is True
    assert retry_res["effect"]["state"] == "applied"
    assert legacy_storage.write_calls == [("sy", "华泰", "CNY-CASH", 70.0)]
    assert legacy_storage.get_holding_fresh("CNY-CASH", "lx", "华泰").quantity == 100.0
    assert legacy_storage.get_holding_fresh("CNY-CASH", "sy", "华泰").quantity == 70.0

    # Re-running Phase 0 now PASSES cleanly!
    phase0_pass = _parse_and_audit_tables(
        {
            "holdings": [],
            "cash_flow": [],
            "nav_history": [],
            "holdings_snapshot": [],
            "transactions": [],
        },
        effects_db_path=eff_db,
        compensation_log_paths=(comp_log,),
        data_dir=data_dir,
    )
    assert phase0_pass["ok"] is True
    assert phase0_pass["blockers"] == []

    # --- Part 3: Full-before (120, 50) allows mark_stale; full-after (100, 70) allows mark_applied ---
    e3 = eff_store.create_version(
        source={**src2, "record_id": "cf_multi_all_before"},
        source_hash=compute_effect_source_hash({**src2, "record_id": "cf_multi_all_before"}),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        e3["effect_id"],
        state="applying",
        fields={
            "before_json": [
                {"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "120.00"},
                {"account": "sy", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "50.00"},
            ],
            "targets_json": [
                CompensationService.serialize_holding(_cash_h("lx", 100.0)),
                CompensationService.serialize_holding(_cash_h("sy", 70.0)),
            ],
        },
        event_type="applying",
        expected_states={"pending"},
    )
    legacy_storage._holdings[("CNY-CASH", "lx", "华泰")] = _cash_h("lx", 120.0)
    legacy_storage._holdings[("CNY-CASH", "sy", "华泰")] = _cash_h("sy", 50.0)
    dry_before = svc.resolve_legacy_applying(
        e3["effect_id"], decision="mark_stale", reason="all at before", dry_run=True
    )
    assert "mark_stale" in dry_before["allowed_decisions"]
    assert "mark_applied" not in dry_before["allowed_decisions"]
    stale_done = svc.resolve_legacy_applying(
        e3["effect_id"],
        decision="mark_stale",
        reason="all at before",
        observed_snapshot_digest=dry_before["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    assert stale_done["effect"]["state"] == "stale"

    # Full-after (100, 70) -> mark_applied allowed
    e4 = eff_store.create_version(
        source={**src2, "record_id": "cf_multi_all_after"},
        source_hash=compute_effect_source_hash({**src2, "record_id": "cf_multi_all_after"}),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        e4["effect_id"],
        state="applying",
        fields={
            "before_json": [
                {"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "120.00"},
                {"account": "sy", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "50.00"},
            ],
            "targets_json": [
                CompensationService.serialize_holding(_cash_h("lx", 100.0)),
                CompensationService.serialize_holding(_cash_h("sy", 70.0)),
            ],
        },
        event_type="applying",
        expected_states={"pending"},
    )
    legacy_storage._holdings[("CNY-CASH", "lx", "华泰")] = _cash_h("lx", 100.0)
    legacy_storage._holdings[("CNY-CASH", "sy", "华泰")] = _cash_h("sy", 70.0)
    dry_after = svc.resolve_legacy_applying(
        e4["effect_id"], decision="mark_applied", reason="all at target", dry_run=True
    )
    assert "mark_applied" in dry_after["allowed_decisions"]
    assert "mark_stale" not in dry_after["allowed_decisions"]
    app_done = svc.resolve_legacy_applying(
        e4["effect_id"],
        decision="mark_applied",
        reason="all at target",
        observed_snapshot_digest=dry_after["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    assert app_done["effect"]["state"] == "applied"


def test_pm_cli_recover_and_resolve_legacy_applying_wiring(tmp_path, monkeypatch):
    import scripts.pm as pm

    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    api = env["api"]

    cf = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="25.00",
        currency="CNY",
        client_request_id="req-cli-recover",
        dry_run=False,
        confirm=True,
    )
    eid = cf["effect"]["effect_id"]
    prev = api.preview_effect(eid, external_action="apply_delta")
    eff_store.update_effect(
        eid,
        state="applying",
        fields={
            "confirmation_json": {
                "storage_backend": "sqlite",
                "sqlite_preconditions": prev["sqlite_preconditions"],
                "preview_hash": prev["preview_hash"],
                "external_action": "apply_delta",
            }
        },
        event_type="applying",
        expected_states={"previewed"},
    )
    monkeypatch.setattr(pm, "_cash_flow_effect_components", lambda: (storage, eff_store, eff_service))

    # CLI recover dry-run
    out = io.StringIO()
    with redirect_stdout(out):
        assert pm.main(["cash-flow", "effects", "recover", "--effect-id", eid, "--json"]) == 0
    payload = json.loads(out.getvalue())
    assert payload["dry_run"] is True
    assert payload["resolution"] == "reset_stale_repreview"

    # CLI recover --apply --confirm
    out2 = io.StringIO()
    with redirect_stdout(out2):
        assert pm.main(["cash-flow", "effects", "recover", "--effect-id", eid, "--apply", "--confirm", "--json"]) == 0
    payload2 = json.loads(out2.getvalue())
    assert payload2["dry_run"] is False
    assert payload2["effect"]["state"] == "stale"


def test_sqlite_recover_first_insert_after_commit_receipt_mismatch_and_both_cli_retry_audit(
    tmp_path, monkeypatch
):
    """Extend review-memo same-identity/same-amount conflict checks to both CLI retries + audit,
    plus pure first-time insert post-commit finalize_applied and receipt mismatch compensation_required."""
    import scripts.pm as pm

    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    comp = env["comp"]
    api = env["api"]

    # 1. First-time insert committed to SQLite (receipt present) -> recover finalize_applied
    cf_ok = api.create_cash_flow(
        account="sy",
        broker="华泰",
        flow_date="2026-07-26",
        amount="30.00",
        currency="CNY",
        client_request_id="req-first-insert-post-commit",
        dry_run=False,
        confirm=True,
    )
    eid_ok = cf_ok["effect"]["effect_id"]
    prev_ok = api.preview_effect(eid_ok, external_action="apply_delta")
    assert prev_ok["sqlite_preconditions"] == [{"exists": False, "record_id": None, "row_version": None}]

    real_confirm_fp = eff_store.confirm_fingerprint
    monkeypatch.setattr(
        eff_store,
        "confirm_fingerprint",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("crash after first-insert commit")),
    )
    with pytest.raises(RuntimeError, match="crash after first-insert commit"):
        api.confirm_effect(
            eid_ok,
            preview_hash=prev_ok["preview_hash"],
            confirm=True,
            external_action="apply_delta",
        )
    monkeypatch.setattr(eff_store, "confirm_fingerprint", real_confirm_fp)

    assert eff_store.get_effect(eid_ok)["state"] == "applying"
    assert storage.holdings.find_holding_decimal_row(account="sy", broker="华泰", asset_id="CNY-CASH")["quantity"] == Decimal("30")
    seq_before = storage.get_write_seq()
    rec_fin = eff_service.recover(eid_ok, dry_run=False, confirm=True)
    assert rec_fin["resolution"] == "finalize_applied"
    assert rec_fin["effect"]["state"] == "applied"
    assert storage.get_write_seq() == seq_before  # zero secondary main-DB write!

    # 2. Receipt version/hash mismatch -> compensation_required (NEVER falls back to reset_stale)
    cf_mm = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="15.00",
        currency="CNY",
        client_request_id="req-receipt-mismatch",
        dry_run=False,
        confirm=True,
    )
    eid_mm = cf_mm["effect"]["effect_id"]
    prev_mm = api.preview_effect(eid_mm, external_action="apply_delta")
    eff_store.update_effect(
        eid_mm,
        state="applying",
        fields={
            "confirmation_json": {
                "storage_backend": "sqlite",
                "sqlite_preconditions": prev_mm["sqlite_preconditions"],
                "preview_hash": prev_mm["preview_hash"],
                "external_action": "apply_delta",
            }
        },
        event_type="applying",
        expected_states={"previewed"},
    )
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO effect_apply_receipts(
                effect_id, effect_version, preview_hash, targets_applied_json,
                futu_posting_account, futu_posting_reference, applied_at_utc
            ) VALUES (?, 99, ?, '[]', NULL, NULL, '2026-07-26T00:00:00Z')
            """,
            (eid_mm, "f" * 64),
        )
    watched = [
        env["data_dir"] / "portfolio.sqlite3",
        env["data_dir"] / "cash_flow_effects.sqlite3",
        env["data_dir"] / "pm_operation_state.sqlite3",
        env["data_dir"] / "compensation_tasks.jsonl",
    ]
    before_bytes = _file_snapshot(watched)
    mm_dry = eff_service.recover(eid_mm, dry_run=True, confirm=True)
    assert mm_dry["resolution"] == "compensation_required"
    assert mm_dry["reason"] == "sqlite_receipt_mismatch"
    assert _file_snapshot(watched) == before_bytes

    mm_applied = eff_service.recover(eid_mm, dry_run=False, confirm=True)
    assert mm_applied["effect"]["state"] == "compensation_pending"
    mm_task_id = mm_applied["task_id"]

    # 3. Verify BOTH CLI retry commands + CLI audit refuse automatic resolution!
    class _FakePortfolio:
        compensation = comp

    class _FakeService:
        portfolio = _FakePortfolio()

    monkeypatch.setattr(pm, "_cash_flow_effect_components", lambda: (storage, eff_store, eff_service))
    monkeypatch.setattr(pm, "_dispatch_effect_receipts", lambda _store: {"sent": 0})
    import src.service.application as app_mod

    monkeypatch.setattr(app_mod, "PortfolioService", lambda: _FakeService())

    out_comp = io.StringIO()
    with redirect_stdout(out_comp):
        rc1 = pm.main(["compensation", "retry", "--task-id", mm_task_id, "--confirm", "--json"])
    assert rc1 != 0
    comp_cli_res = json.loads(out_comp.getvalue())
    assert comp_cli_res["success"] is False
    assert comp_cli_res["supported"] is False

    out_eff_retry = io.StringIO()
    with redirect_stdout(out_eff_retry):
        rc2 = pm.main(["cash-flow", "effects", "retry", "--effect-id", eid_mm, "--confirm", "--json"])
    assert rc2 != 0
    eff_retry_res = json.loads(out_eff_retry.getvalue())
    assert eff_retry_res["success"] is False
    assert eff_store.get_effect(eid_mm)["state"] == "compensation_pending"

    out_audit = io.StringIO()
    with redirect_stdout(out_audit):
        pm.main(["cash-flow", "effects", "audit", "--account", "lx", "--json"])
    audit_cli_res = json.loads(out_audit.getvalue())
    assert audit_cli_res["finalized_compensations"] == []
    assert eff_store.get_effect(eid_mm)["state"] == "compensation_pending"


def test_pm_cli_resolve_legacy_applying_single_target_observed_balance_shorthand(tmp_path, monkeypatch):
    import scripts.pm as pm

    data_dir = tmp_path / "legacy_cli"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: "2026-07-01" if key == "cash_flow.effects.cutover_date" else default,
    )
    eff_store = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir / "cash_flow_effects.sqlite3",
    )
    legacy_storage = _FakeLegacyFeishuStorage(holdings=[_cash_h("lx", 100.0)], flows=[])
    comp = CompensationService(storage=legacy_storage, queue_file=data_dir / "compensation_tasks.jsonl")
    svc = CashFlowEffectService(
        storage=legacy_storage,
        store=eff_store,
        calendar=_OfflineCalendar(),
        compensation=comp,
    )
    src = {
        "record_id": "cf_cli_legacy",
        "account": "lx",
        "broker": "华泰",
        "currency": "CNY",
        "signed_amount": "-30.00",
        "flow_date": "2026-07-26",
    }
    eff = eff_store.create_version(
        source=src,
        source_hash=compute_effect_source_hash(src),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        eff["effect_id"],
        state="applying",
        fields={
            "before_json": [{"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "130.00"}],
            "targets_json": [CompensationService.serialize_holding(_cash_h("lx", 100.0))],
        },
        event_type="applying",
        expected_states={"pending"},
    )
    monkeypatch.setattr(pm, "_cash_flow_effect_components", lambda: (legacy_storage, eff_store, svc))

    out_dry = io.StringIO()
    with redirect_stdout(out_dry):
        assert pm.main([
            "cash-flow", "effects", "resolve-legacy-applying",
            "--effect-id", eff["effect_id"],
            "--decision", "mark_applied",
            "--observed-balance", "100.00",
            "--reason", "verified on broker statement",
            "--json",
        ]) == 0
    dry_res = json.loads(out_dry.getvalue())
    assert dry_res["dry_run"] is True
    assert dry_res["decision_valid"] is True

    out_apply = io.StringIO()
    with redirect_stdout(out_apply):
        assert pm.main([
            "cash-flow", "effects", "resolve-legacy-applying",
            "--effect-id", eff["effect_id"],
            "--decision", "mark_applied",
            "--observed-balance", "100.00",
            "--reason", "verified on broker statement",
            "--confirm",
            "--json",
        ]) == 0
    apply_res = json.loads(out_apply.getvalue())
    assert apply_res["dry_run"] is False
    assert apply_res["effect"]["state"] == "applied"


# ========== Regression Tests for Review Findings #01-#04, #06-#07, #09-#11 ==========


def test_finding_01_path_b_rejects_sqlite_effects_and_blocks_ordinary_compensation(
    tmp_path, monkeypatch
):
    """Finding #01 [Critical]: Path B resolve_legacy_applying strictly refuses SQLite backend/effects."""
    import scripts.pm as pm

    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    api = env["api"]
    comp = env["comp"]

    # Seed lx=100, deposit +40 -> applied (lx=140), then correct cash flow to sy (frozen: lx->100, sy->insert 40)
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
    )
    created = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-f01-1",
        dry_run=False,
        confirm=True,
    )
    rid = created["record_id"]
    e1_id = created["effect"]["effect_id"]
    p1 = api.preview_effect(e1_id, external_action="apply_delta")
    api.confirm_effect(
        e1_id,
        preview_hash=p1["preview_hash"],
        external_action="apply_delta",
        confirm=True,
    )
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("140")

    # Correct cash_flow to sy, reconcile, scan -> v2 (mixed group: lx 140->100, sy insert 40)
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("UPDATE cash_flow SET account = 'sy', dedup_key = NULL WHERE record_id = ?", (rid,))
    storage.reconcile_cash_flows(record_id=rid, dry_run=False)
    eff_service.scan()
    e2 = eff_store.get_latest_for_record(rid, effect_kind="cash_flow")
    e2_id = e2["effect_id"]
    p2 = api.preview_effect(e2_id, external_action="apply_delta")

    # Simulate interruption right before apply_cash_effect_atomic commits, then independent insert sy=40
    eff_store.update_effect(
        e2_id,
        state="applying",
        fields={
            "confirmation_json": {
                "storage_backend": "sqlite",
                "sqlite_preconditions": p2["sqlite_preconditions"],
                "preview_hash": p2["preview_hash"],
                "external_action": "apply_delta",
                "historical_apply": False,
            }
        },
        event_type="applying",
        expected_states={"previewed"},
        expected_preview_hash=p2["preview_hash"],
    )
    storage.holdings.create_holding_decimal(
        account="sy",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="40.00",
        currency="CNY",
    )

    # Path B dry-run AND confirm MUST reject SQLite backend BEFORE observing targets (zero writes)
    for dry_flag, conf_flag in ((True, False), (False, True)):
        with pytest.raises(CashFlowEffectConflictError) as b_err:
            eff_service.resolve_legacy_applying(
                e2_id,
                decision="mark_compensation_pending",
                reason="attempt bypass",
                dry_run=dry_flag,
                confirm=conf_flag,
            )
        assert b_err.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"
        assert b_err.value.status_code == 409

    # Even via CLI resolve-legacy-applying on SQLite backend -> rejected!
    monkeypatch.setattr(pm, "_cash_flow_effect_components", lambda: (storage, eff_store, eff_service))
    with pytest.raises(CashFlowEffectConflictError) as cli_err:
        pm.main([
            "cash-flow", "effects", "resolve-legacy-applying",
            "--effect-id", e2_id,
            "--decision", "mark_compensation_pending",
            "--reason", "cli bypass attempt",
            "--json",
        ])
    assert cli_err.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"

    # Even if paired with a Feishu backend object, SQLite protocol markers on effect MUST be rejected!
    fake_feishu = _FakeLegacyFeishuStorage(holdings=[], flows=[])
    feishu_svc = CashFlowEffectService(
        storage=fake_feishu,
        store=eff_store,
        calendar=_OfflineCalendar(),
        compensation=comp,
    )
    with pytest.raises(CashFlowEffectConflictError) as marker_err:
        feishu_svc.resolve_legacy_applying(
            e2_id,
            decision="mark_compensation_pending",
            reason="marker bypass attempt",
            dry_run=True,
        )
    assert marker_err.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"

    # Zero mutation to balances, effect still applying, no receipt, no compensation task yet
    assert eff_store.get_effect(e2_id)["state"] == "applying"
    assert storage.holdings.get_effect_apply_receipt(e2_id) is None
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("140")
    assert comp.list_tasks(include_resolved=True) == []

    # Path A recover -> compensation_required -> neither retry nor audit can auto-close or mutate lx
    rec = eff_service.recover(e2_id, dry_run=False, confirm=True)
    assert rec["resolution"] == "compensation_required"
    task_id = rec["task_id"]
    assert comp.get_task(task_id)["supported"] is False
    assert comp.retry(task_id, confirm=True)["success"] is False
    assert eff_service.retry(e2_id, confirm=True)["success"] is False
    audit_res = eff_service.audit()
    assert audit_res["finalized_compensations"] == []
    assert eff_store.get_effect(e2_id)["state"] == "compensation_pending"
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("140")
    assert storage.holdings.find_holding_decimal_row(
        account="sy", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("40")
    assert storage.holdings.get_effect_apply_receipt(e2_id) is None


def test_finding_02_double_preview_and_concurrent_preview_replacement_guard(
    tmp_path, monkeypatch
):
    """Finding #02 [High]: Confirming preview A after preview B (or concurrent preview) fails closed."""
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    api = env["api"]

    storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
    )
    created = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-f02-1",
        dry_run=False,
        confirm=True,
    )
    eid = created["effect"]["effect_id"]

    # Serial double preview: Preview A (apply_delta -> 140), then Preview B (already_reflected -> 100)
    prev_a = api.preview_effect(eid, external_action="apply_delta")
    prev_b = api.preview_effect(eid, external_action="already_reflected")
    assert prev_a["preview_hash"] != prev_b["preview_hash"]
    assert eff_store.get_effect(eid)["preview_hash"] == prev_b["preview_hash"]

    # Confirming stale Preview A MUST fail closed with zero balance write & keep Preview B intact
    with pytest.raises(ValueError, match="preview hash is stale"):
        api.confirm_effect(
            eid,
            preview_hash=prev_a["preview_hash"],
            external_action="apply_delta",
            confirm=True,
        )
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("100")
    assert eff_store.get_effect(eid)["state"] == "previewed"
    assert eff_store.get_effect(eid)["preview_hash"] == prev_b["preview_hash"]

    # Concurrent preview replacement between read and update_effect(state='applying')
    prev_a2 = api.preview_effect(eid, external_action="apply_delta")
    orig_update = eff_store.update_effect
    injected = {"done": False}

    def _racy_update(effect_id, *args, **kwargs):
        if kwargs.get("state") == "applying" and not injected["done"]:
            injected["done"] = True
            # Simulate a concurrent preview B overwriting preview_hash right before applying CAS
            orig_update(
                effect_id,
                state="previewed",
                fields={"preview_hash": prev_b["preview_hash"], "targets_json": prev_b["targets"]},
                event_type="previewed",
                expected_states={"previewed"},
            )
        return orig_update(effect_id, *args, **kwargs)

    monkeypatch.setattr(eff_store, "update_effect", _racy_update)
    with pytest.raises(ValueError, match="preview hash is stale"):
        api.confirm_effect(
            eid,
            preview_hash=prev_a2["preview_hash"],
            external_action="apply_delta",
            confirm=True,
        )
    monkeypatch.setattr(eff_store, "update_effect", orig_update)
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("100")
    assert storage.holdings.get_effect_apply_receipt(eid) is None

    # Re-preview A cleanly, simulate post-commit crash (receipt written, effect still applying), then recover
    prev_final = api.preview_effect(eid, external_action="apply_delta")
    orig_apply_atomic = storage.holdings.apply_cash_effect_atomic

    def _commit_then_crash(**kwargs):
        orig_apply_atomic(**kwargs)
        raise RuntimeError("simulated post-commit crash before applied")

    # Directly verify matching receipt + effect.preview_hash recovers cleanly to finalize_applied
    eff_store.update_effect(
        eid,
        state="applying",
        fields={
            "confirmation_json": {
                "storage_backend": "sqlite",
                "sqlite_preconditions": prev_final["sqlite_preconditions"],
                "preview_hash": prev_final["preview_hash"],
                "external_action": "apply_delta",
                "historical_apply": False,
            }
        },
        event_type="applying",
        expected_states={"previewed"},
        expected_preview_hash=prev_final["preview_hash"],
    )
    orig_apply_atomic(
        effect_id=eid,
        effect_version=int(eff_store.get_effect(eid)["version"]),
        preview_hash=prev_final["preview_hash"],
        targets=[{
            "account": "lx",
            "broker": "华泰",
            "asset_id": "CNY-CASH",
            "asset_name": "人民币现金",
            "asset_type": "cash",
            "currency": "CNY",
            "quantity": "140.00",
        }],
        preconditions=prev_final["sqlite_preconditions"],
    )
    rec = eff_service.recover(eid, dry_run=False, confirm=True)
    assert rec["resolution"] == "finalize_applied"
    assert eff_store.get_effect(eid)["state"] == "applied"
    assert eff_store.get_effect(eid)["preview_hash"] == prev_final["preview_hash"]
    assert storage.holdings.get_effect_apply_receipt(eid)["preview_hash"] == prev_final["preview_hash"]


def test_finding_03_futu_to_manual_correction_requires_compound_confirmation_and_locks(
    tmp_path, monkeypatch
):
    """Finding #03 [High]: Futu -> Manual correction (same-account and cross-account) tracks old managed leg."""
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    evidence = env["evidence"]
    api = env["api"]

    evidence.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-f03",
            "cash_read_started_at": "2026-07-26T10:00:00+08:00",
            "observed_at_utc": "2026-07-26T02:00:05Z",
        },
    )
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="500.00",
        currency="CNY",
    )
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
    )
    storage.holdings.create_holding_decimal(
        account="sy",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="50.00",
        currency="CNY",
    )

    # 1. Pure Futu deposit +40 confirmed as record_only with valid posting
    created = api.create_cash_flow(
        account="lx",
        broker="富途",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-f03-1",
        dry_run=False,
        confirm=True,
    )
    rid = created["record_id"]
    e1_id = created["effect"]["effect_id"]
    posting_1 = {"reference": "FT-F03-1", "posted_at": "2026-07-26T09:00:00+08:00"}
    p1 = api.preview_effect(e1_id, futu_posting=posting_1)
    assert p1["mode"] == "record_only"
    c1 = api.confirm_effect(
        e1_id,
        preview_hash=p1["preview_hash"],
        futu_posting=posting_1,
        confirm=True,
    )
    assert c1["effect"]["state"] == "record_only"

    # 2. Same-account Futu -> Manual (lx/富途 -> lx/华泰)
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("UPDATE cash_flow SET broker = '华泰', dedup_key = NULL WHERE record_id = ?", (rid,))
    storage.reconcile_cash_flows(record_id=rid, dry_run=False)
    eff_service.scan()
    e2 = eff_store.get_latest_for_record(rid, effect_kind="cash_flow")
    e2_id = e2["effect_id"]
    assert e2_id != e1_id

    # Missing futu_posting MUST fail!
    with pytest.raises(ValueError, match="broker posting reference"):
        api.preview_effect(e2_id, external_action="apply_delta")
    # Missing external_action MUST fail!
    posting_rev = {"reference": "FT-F03-REV-1", "posted_at": "2026-07-26T09:30:00+08:00"}
    with pytest.raises(ValueError, match="external_action"):
        api.preview_effect(e2_id, futu_posting=posting_rev)

    # Both provided -> compound_cross_broker=True, manual leg +40, Futu zero increment
    p2 = api.preview_effect(
        e2_id,
        futu_posting=posting_rev,
        external_action="apply_delta",
    )
    assert p2["compound_cross_broker"] is True
    assert p2["futu_posting"]["account"] == "lx"
    assert p2["futu_posting"]["signed_amount"] == "-40.00"
    c2 = api.confirm_effect(
        e2_id,
        preview_hash=p2["preview_hash"],
        futu_posting=posting_rev,
        external_action="apply_delta",
        confirm=True,
    )
    assert c2["effect"]["state"] == "applied"
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("140")
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="富途", asset_id="CNY-CASH"
    )["quantity"] == Decimal("500")

    # 3. Cross-account Futu -> Manual (lx/富途 -> sy/华泰): affected accounts include BOTH lx & sy
    created2 = api.create_cash_flow(
        account="lx",
        broker="富途",
        flow_date="2026-07-26",
        amount="25.00",
        currency="CNY",
        client_request_id="req-f03-2",
        dry_run=False,
        confirm=True,
    )
    rid2 = created2["record_id"]
    e3_id = created2["effect"]["effect_id"]
    posting_2 = {"reference": "FT-F03-2", "posted_at": "2026-07-26T09:05:00+08:00"}
    p3 = api.preview_effect(e3_id, futu_posting=posting_2)
    api.confirm_effect(e3_id, preview_hash=p3["preview_hash"], futu_posting=posting_2, confirm=True)

    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            "UPDATE cash_flow SET account = 'sy', broker = '华泰', dedup_key = NULL WHERE record_id = ?",
            (rid2,),
        )
    storage.reconcile_cash_flows(record_id=rid2, dry_run=False)
    eff_service.scan()
    e4 = eff_store.get_latest_for_record(rid2, effect_kind="cash_flow")
    assert eff_service._effect_accounts(e4) == {"lx", "sy"}

    posting_rev2 = {"reference": "FT-F03-REV-2", "posted_at": "2026-07-26T09:35:00+08:00"}
    p4 = api.preview_effect(
        e4["effect_id"],
        futu_posting=posting_rev2,
        external_action="apply_delta",
    )
    assert p4["compound_cross_broker"] is True
    assert p4["futu_posting"]["account"] == "lx"
    api.confirm_effect(
        e4["effect_id"],
        preview_hash=p4["preview_hash"],
        futu_posting=posting_rev2,
        external_action="apply_delta",
        confirm=True,
    )
    assert storage.holdings.find_holding_decimal_row(
        account="sy", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("75")
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="富途", asset_id="CNY-CASH"
    )["quantity"] == Decimal("500")

    # 4. Historical baseline record_only (flow_date < cutover, no futu_posting) is NOT treated as active Futu leg
    hist_src = {
        "record_id": "cf_hist_futu",
        "account": "lx",
        "broker": "富途",
        "currency": "CNY",
        "signed_amount": "30.00",
        "flow_date": "2026-07-01",
    }
    hist_v1 = eff_store.create_version(
        source=hist_src,
        source_hash=compute_effect_source_hash(hist_src),
        state="record_only",
        mode="record_only",
    )
    new_src = {
        "record_id": "cf_hist_futu",
        "account": "lx",
        "broker": "华泰",
        "currency": "CNY",
        "signed_amount": "30.00",
        "flow_date": "2026-07-26",
    }
    hist_v2 = eff_store.create_version(
        source=new_src,
        source_hash=compute_effect_source_hash(new_src),
        state="pending",
        mode="apply",
    )
    assert eff_store.get_previous_applied(hist_v2["effect_id"]) is None
    assert hist_v1["state"] == "record_only"


def test_finding_04_futu_aliases_with_outer_parens_and_effect_recheck_blocked(
    tmp_path, monkeypatch
):
    """Finding #04 [High]: Outer-wrapped Futu aliases and mutated source brokers cannot write manual cash."""
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    evidence = env["evidence"]
    api = env["api"]

    evidence.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-f04",
            "cash_read_started_at": "2026-07-26T10:00:00+08:00",
            "observed_at_utc": "2026-07-26T02:00:05Z",
        },
    )

    # 1. Create cash flow with outer-parenthesized fullwidth Futu alias -> 422 NON_CANONICAL_FUTU_BROKER
    for alias in ("（Ｆｕｔｕ）", "(Futu)", "【富途】", "((Moomoo))"):
        with pytest.raises(BrokerPolicyError) as err:
            api.create_cash_flow(
                account="lx",
                broker=alias,
                flow_date="2026-07-26",
                amount="40.00",
                currency="CNY",
                client_request_id=f"req-f04-{alias}",
                dry_run=False,
                confirm=True,
            )
        assert err.value.code == "NON_CANONICAL_FUTU_BROKER"
        assert err.value.status_code == 422

    # Unmanaged account sy with outer-wrapped Futu alias -> 409 AMBIGUOUS_FUTU_BROKER_ALIAS
    with pytest.raises(BrokerPolicyError) as unm_err:
        api.create_cash_flow(
            account="sy",
            broker="（Ｆｕｔｕ）",
            flow_date="2026-07-26",
            amount="40.00",
            currency="CNY",
            client_request_id="req-f04-sy",
            dry_run=False,
            confirm=True,
        )
    assert unm_err.value.code == "AMBIGUOUS_FUTU_BROKER_ALIAS"
    assert unm_err.value.status_code == 409

    # 2. Existing cash flow mutated in DB to fullwidth "Ｆｕｔｕ" -> reconcile + scan -> preview BLOCKS!
    created = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-f04-mutate",
        dry_run=False,
        confirm=True,
    )
    rid = created["record_id"]
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("UPDATE cash_flow SET broker = 'Ｆｕｔｕ', dedup_key = NULL WHERE record_id = ?", (rid,))
    storage.reconcile_cash_flows(record_id=rid, dry_run=False)
    eff_service.scan()
    bad_eff = eff_store.get_latest_for_record(rid, effect_kind="cash_flow")
    with pytest.raises(BrokerPolicyError) as eff_err:
        api.preview_effect(bad_eff["effect_id"], external_action="apply_delta")
    assert eff_err.value.code == "NON_CANONICAL_FUTU_BROKER"
    assert eff_store.get_effect(bad_eff["effect_id"])["state"] == "blocked"
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="Ｆｕｔｕ", asset_id="CNY-CASH"
    ) is None


def test_finding_06_cli_manual_fx_correction_preflights_before_primary_write(
    tmp_path, monkeypatch
):
    """Finding #06 [High]: CLI reconcile with conflicting FX rejects BEFORE mutating primary DB."""
    import io
    from contextlib import redirect_stdout
    import scripts.pm as pm
    import src.app.operation_state_store as op_mod
    import src.storage as storage_mod
    from src.app.operation_state._fx_confirmation_mixin import FXConfirmationConflictError

    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    op_store = env["op_store"]
    api = env["api"]

    # 1. Create USD 100 at 7.2 with provider FX evidence
    created = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="100.00",
        currency="USD",
        exchange_rate="7.2",
        rate_date="2026-07-26",
        rate_source="provider:fx",
        exchange_rate_evidence_type="provider",
        client_request_id="req-f06-1",
        dry_run=False,
        confirm=True,
    )
    rid = created["record_id"]

    # Wire CLI to isolated storage + operation store
    monkeypatch.setattr(storage_mod, "create_storage", lambda: storage)
    monkeypatch.setattr(
        op_mod.OperationStateStore,
        "resolve_db_path",
        classmethod(lambda cls, data_dir=None: op_store.db_path),
    )
    monkeypatch.setattr(
        op_mod.OperationStateStore,
        "resolve_db_path_read_only",
        classmethod(lambda cls, data_dir=None: op_store.db_path),
    )

    # Attempt CLI manual override 7.2 -> 7.1 with bank:slip -> MUST fail BEFORE changing primary DB!
    with pytest.raises(FXConfirmationConflictError) as conflict:
        pm.main([
            "cash-flow", "reconcile",
            "--record-id", rid,
            "--exchange-rate", "7.1",
            "--rate-date", "2026-07-26",
            "--rate-source", "bank:slip",
            "--apply", "--confirm", "--json",
        ])
    assert conflict.value.code == "FX_CONFIRMATION_CONFLICT"

    # Verify primary DB STILL has 7.2 / 720 (ZERO mutation!) and op store STILL has 7.2 / 720
    live = storage.get_raw_cash_flows(record_id=rid)[0].canonical_fields()
    assert Decimal(str(live["exchange_rate"])) == Decimal("7.2")
    assert Decimal(str(live["cny_amount"])) == Decimal("720")
    latest_fx = op_store.latest_fx_confirmation(rid)
    assert Decimal(str(latest_fx["exchange_rate"])) == Decimal("7.2")

    # 2. Fresh pending USD row with NO existing FX confirmation -> CLI succeeds AND same-request replay succeeds!
    pending_rid = "cf_f06_pending"
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow(
                record_id, flow_date, account, broker, amount, currency,
                flow_type, exchange_rate, cny_amount, dedup_key, source,
                created_at_utc, updated_at_utc
            ) VALUES (?, '2026-07-26', 'lx', '华泰', '50.00', 'USD', 'DEPOSIT', NULL, NULL, NULL, 'manual', '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z')
            """,
            (pending_rid,),
        )
    out1 = io.StringIO()
    with redirect_stdout(out1):
        assert pm.main([
            "cash-flow", "reconcile",
            "--record-id", pending_rid,
            "--exchange-rate", "7.15",
            "--rate-date", "2026-07-26",
            "--rate-source", "bank:slip-1",
            "--apply", "--confirm", "--json",
        ]) == 0
    res1 = json.loads(out1.getvalue())
    assert res1["success"] is True
    assert res1["fx_confirmation_id"]

    # Same-request replay succeeds idempotently with same confirmation_id!
    out2 = io.StringIO()
    with redirect_stdout(out2):
        assert pm.main([
            "cash-flow", "reconcile",
            "--record-id", pending_rid,
            "--exchange-rate", "7.15",
            "--rate-date", "2026-07-26",
            "--rate-source", "bank:slip-1",
            "--apply", "--confirm", "--json",
        ]) == 0
    res2 = json.loads(out2.getvalue())
    assert res2["success"] is True
    assert res2["fx_confirmation_id"] == res1["fx_confirmation_id"]


def test_finding_07_pure_manual_requires_explicit_external_action(tmp_path, monkeypatch):
    """Finding #07 [High]: Pure manual preview/confirm reject omitted or invalid external_action."""
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_service = env["eff_service"]
    api = env["api"]

    storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
    )
    eff_service.initialize_fingerprints(account="lx")

    created = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-f07-1",
        dry_run=False,
        confirm=True,
    )
    eid = created["effect"]["effect_id"]

    # Omitted external_action MUST fail on preview_effect (no auto-detect!)
    with pytest.raises(ValueError, match="explicit external_action"):
        api.preview_effect(eid)
    # Invalid enum MUST fail on preview_effect
    with pytest.raises(ValueError, match="invalid external_action"):
        api.preview_effect(eid, external_action="bogus_action")

    # Explicit preview works, then confirm omitting external_action MUST fail
    prev = api.preview_effect(eid, external_action="apply_delta")
    with pytest.raises(ValueError, match="explicit external_action"):
        api.confirm_effect(eid, preview_hash=prev["preview_hash"], confirm=True)
    # Balance still 100
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("100")

    # Explicit confirm with apply_delta succeeds -> 140
    done = api.confirm_effect(
        eid,
        preview_hash=prev["preview_hash"],
        external_action="apply_delta",
        confirm=True,
    )
    assert done["effect"]["state"] == "applied"
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("140")

    # Explicit already_reflected also works on a second cash flow
    created2 = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="10.00",
        currency="CNY",
        client_request_id="req-f07-2",
        dry_run=False,
        confirm=True,
    )
    eid2 = created2["effect"]["effect_id"]
    prev2 = api.preview_effect(eid2, external_action="already_reflected")
    done2 = api.confirm_effect(
        eid2,
        preview_hash=prev2["preview_hash"],
        external_action="already_reflected",
        confirm=True,
    )
    assert done2["effect"]["state"] == "applied"
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("140")


def test_finding_09_terminal_replay_requires_exact_confirmation_parameters(
    tmp_path, monkeypatch
):
    """Finding #09 [Medium]: Terminal replay rejects omitted, extra, opposite action, or historical_apply mismatch."""
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    evidence = env["evidence"]
    api = env["api"]

    evidence.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-f09",
            "cash_read_started_at": "2026-07-26T10:00:00+08:00",
            "observed_at_utc": "2026-07-26T02:00:05Z",
        },
    )

    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="500.00",
        currency="CNY",
    )
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
    )

    # 1. Pure Futu confirmed with posting -> extra external_action or historical_apply=True MUST fail
    c_futu = api.create_cash_flow(
        account="lx",
        broker="富途",
        flow_date="2026-07-26",
        amount="50.00",
        currency="CNY",
        client_request_id="req-f09-futu",
        dry_run=False,
        confirm=True,
    )
    eid_f = c_futu["effect"]["effect_id"]
    posting = {"reference": "FT-F09-1", "posted_at": "2026-07-26T09:00:00+08:00"}
    pf = api.preview_effect(eid_f, futu_posting=posting)
    api.confirm_effect(eid_f, preview_hash=pf["preview_hash"], futu_posting=posting, confirm=True)

    # Exact replay succeeds
    rep_f = api.confirm_effect(
        eid_f, preview_hash=pf["preview_hash"], futu_posting=posting, confirm=True
    )
    assert rep_f["idempotent_replay"] is True

    # Extra external_action -> EFFECT_ALREADY_FINALIZED
    with pytest.raises(CashFlowEffectConflictError) as err1:
        api.confirm_effect(
            eid_f,
            preview_hash=pf["preview_hash"],
            futu_posting=posting,
            external_action="apply_delta",
            confirm=True,
        )
    assert err1.value.code == "EFFECT_ALREADY_FINALIZED"

    # historical_apply=True -> EFFECT_ALREADY_FINALIZED
    with pytest.raises(CashFlowEffectConflictError) as err2:
        api.confirm_effect(
            eid_f,
            preview_hash=pf["preview_hash"],
            futu_posting=posting,
            historical_apply=True,
            confirm=True,
        )
    assert err2.value.code == "EFFECT_ALREADY_FINALIZED"

    # 2. Pure manual confirmed with apply_delta -> omitted, opposite, or extra posting MUST fail
    c_man = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="20.00",
        currency="CNY",
        client_request_id="req-f09-man",
        dry_run=False,
        confirm=True,
    )
    eid_m = c_man["effect"]["effect_id"]
    pm_prev = api.preview_effect(eid_m, external_action="apply_delta")
    api.confirm_effect(
        eid_m,
        preview_hash=pm_prev["preview_hash"],
        external_action="apply_delta",
        confirm=True,
    )

    # Exact replay succeeds
    rep_m = api.confirm_effect(
        eid_m,
        preview_hash=pm_prev["preview_hash"],
        external_action="apply_delta",
        confirm=True,
    )
    assert rep_m["idempotent_replay"] is True

    for bad_kwargs in (
        {"external_action": None},
        {"external_action": "already_reflected"},
        {"external_action": "apply_delta", "historical_apply": True},
        {"external_action": "apply_delta", "futu_posting": posting},
    ):
        with pytest.raises(CashFlowEffectConflictError) as err_m:
            api.confirm_effect(
                eid_m,
                preview_hash=pm_prev["preview_hash"],
                confirm=True,
                **bad_kwargs,
            )
        assert err_m.value.code == "EFFECT_ALREADY_FINALIZED"


def test_finding_10_cash_target_overflow_rejected_in_preview_without_compensation(
    tmp_path, monkeypatch
):
    """Finding #10 [Medium]: Decimal target overflow fails 422 in preview and never enters applying/compensation."""
    from src.storage.sqlite.connection import NumericDomainError

    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    api = env["api"]

    # 1. One cent below ceiling (999999999999.98 + 0.01 = 999999999999.99) succeeds cleanly in Decimal!
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="999999999999.98",
        currency="CNY",
    )
    c1 = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="0.01",
        currency="CNY",
        client_request_id="req-f10-ok",
        dry_run=False,
        confirm=True,
    )
    e1 = c1["effect"]["effect_id"]
    p1 = api.preview_effect(e1, external_action="apply_delta")
    assert p1["target_rows"][0]["target_quantity"] == "999999999999.99"
    api.confirm_effect(
        e1,
        preview_hash=p1["preview_hash"],
        external_action="apply_delta",
        confirm=True,
    )
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("999999999999.99")

    # 2. At ceiling (999999999999.99 + 0.01 = 1000000000000.00) -> rejected in PREVIEW with 422!
    c2 = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-27",
        amount="0.01",
        currency="CNY",
        client_request_id="req-f10-over",
        remark="overflow test",
        dry_run=False,
        confirm=True,
    )
    e2 = c2["effect"]["effect_id"]
    with pytest.raises(NumericDomainError) as ov_err:
        api.preview_effect(e2, external_action="apply_delta")
    assert ov_err.value.code == "NUMERIC_PRECISION_EXCEEDED"
    assert ov_err.value.status_code == 422
    assert eff_store.get_effect(e2)["state"] == "blocked"
    assert eff_store.get_effect(e2)["compensation_task_id"] is None
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("999999999999.99")

    # 3. Mixed group (lx valid reversal, sy overflow target) -> rejected in PREVIEW with 422, zero writes!
    storage.holdings.create_holding_decimal(
        account="sy",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="999999999999.99",
        currency="CNY",
    )
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            "UPDATE cash_flow SET account = 'sy', dedup_key = NULL WHERE record_id = ?",
            (c1["record_id"],),
        )
    storage.reconcile_cash_flows(record_id=c1["record_id"], dry_run=False)
    eff_service.scan()
    e_mix = eff_store.get_latest_for_record(c1["record_id"], effect_kind="cash_flow")
    with pytest.raises(NumericDomainError) as mix_err:
        api.preview_effect(e_mix["effect_id"], external_action="apply_delta")
    assert mix_err.value.code == "NUMERIC_PRECISION_EXCEEDED"
    assert eff_store.get_effect(e_mix["effect_id"])["state"] == "blocked"
    assert eff_store.get_effect(e_mix["effect_id"])["compensation_task_id"] is None


def test_finding_11_step_b_drift_rejection_leaves_cold_operation_db_uncreated(
    tmp_path, monkeypatch
):
    """Finding #11 [Medium]: Cold-start Step B drift rejection must NOT create pm_operation_state.sqlite3."""
    data_dir = tmp_path / "cold_step_b"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)

    storage = SqliteStorage(
        db_path=data_dir / "portfolio.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="manual")
    evidence = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")

    op_db_path = data_dir / "pm_operation_state.sqlite3"
    assert not op_db_path.exists()

    def _mutate_rate_after_step_a(rid: str, _replayed: bool) -> None:
        with storage.connection_manager.write_transaction() as conn:
            conn.execute(
                "UPDATE cash_flow SET exchange_rate = '7.1', cny_amount = '710' WHERE record_id = ?",
                (rid,),
            )

    # Note: operation_store=None (default lazy initialization)
    api = CashFlowApiService(
        storage=storage,
        operation_store=None,
        evidence_store=evidence,
        after_step_a_hook=_mutate_rate_after_step_a,
    )
    with pytest.raises(CashFlowApiError) as drift_err:
        api.create_cash_flow(
            account="lx",
            broker="华泰",
            flow_date="2026-07-26",
            amount="100.00",
            currency="USD",
            exchange_rate="7.2",
            rate_date="2026-07-26",
            rate_source="provider:fx",
            exchange_rate_evidence_type="provider",
            client_request_id="req-f11-cold",
            dry_run=False,
            confirm=True,
        )
    assert drift_err.value.code == "CASH_FLOW_ROW_DRIFTED"
    assert drift_err.value.status_code == 409
    # Operation DB MUST STILL NOT EXIST on disk!
    assert not op_db_path.exists()


def test_r01_cash_flow_leg_and_recover_reject_existing_broker_alias_collision(
    tmp_path, monkeypatch
):
    """R01 [High]: Cash-flow leg preview/confirm, apply_cash_effect_atomic, and recover reject pre-existing broker alias collision."""
    from src.domain.holding_mutations import HoldingMutationConflictError

    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    api = env["api"]

    # Create IBKR cash flow first (no holding row yet)
    cf = api.create_cash_flow(
        account="lx",
        broker="IBKR",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-r01-cf",
        dry_run=False,
        confirm=True,
    )
    eid = cf["effect"]["effect_id"]
    prev = api.preview_effect(eid, external_action="apply_delta")

    # Simulate direct DB/import insertion of conflicting lowercase 'ibkr' CASH holding
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="ibkr",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="40.00",
        currency="CNY",
    )

    # 1. Re-previewing IBKR effect MUST fail 409 AMBIGUOUS_BROKER_NAME (never merge or create duplicate!)
    with pytest.raises(BrokerPolicyError) as prev_err:
        api.preview_effect(eid, external_action="apply_delta")
    assert prev_err.value.code == "AMBIGUOUS_BROKER_NAME"
    assert prev_err.value.status_code == 409

    # 2. Direct atomic apply guard inside BEGIN IMMEDIATE also rejects alias conflict!
    with pytest.raises(HoldingMutationConflictError):
        storage.holdings.apply_cash_effect_atomic(
            effect_id=eid,
            effect_version=1,
            preview_hash=prev["preview_hash"],
            targets=[{
                "account": "lx",
                "broker": "IBKR",
                "asset_id": "CNY-CASH",
                "asset_name": "人民币现金",
                "asset_type": "cash",
                "currency": "CNY",
                "quantity": "40.00",
            }],
            preconditions=prev["sqlite_preconditions"],
        )

    # 3. If effect was interrupted in applying before ibkr appeared -> recover MUST choose compensation_required (NOT reset_stale_repreview!)
    eff_store.update_effect(
        eid,
        state="applying",
        fields={
            "confirmation_json": {
                "storage_backend": "sqlite",
                "sqlite_preconditions": prev["sqlite_preconditions"],
                "preview_hash": prev["preview_hash"],
                "external_action": "apply_delta",
                "historical_apply": False,
            }
        },
        event_type="applying",
        expected_states={"blocked"},
    )
    dry_rec = eff_service.recover(eid, dry_run=True)
    assert dry_rec["resolution"] == "compensation_required"
    assert any(c["kind"] == "conflicting_broker_alias_exists" for c in dry_rec["conflicts"])
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="IBKR", asset_id="CNY-CASH"
    ) is None


def test_r02_interrupted_compensation_handoff_recovery_legacy_feishu_and_sqlite(
    tmp_path, monkeypatch
):
    """R02 [High]: Interrupted compensation handoff (after JSONL record, before update_effect) resumes cleanly without duplicate tasks or extra writes."""
    # --- Part A: Legacy Feishu single-target & multi-target interrupted handoffs ---
    data_dir = tmp_path / "r02_legacy"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: "2026-07-01" if key == "cash_flow.effects.cutover_date" else default,
    )

    eff_store = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir / "cash_flow_effects.sqlite3",
    )
    comp_log = data_dir / "compensation_tasks.jsonl"

    def _make_legacy_flow(rid: str, account: str, amount: str) -> CashFlow:
        m = ManualCashFlowFacts.require(
            RawCashFlowRecord(
                record_id=rid,
                raw_fields={
                    "flow_date": date(2026, 7, 26),
                    "account": account,
                    "broker": "华泰",
                    "amount": Decimal(amount),
                    "currency": "CNY",
                },
                source="feishu",
            )
        )
        return CashFlow(
            record_id=rid,
            flow_date=date(2026, 7, 26),
            account=account,
            broker="华泰",
            amount=float(amount),
            currency="CNY",
            flow_type=m.expected_flow_type,
            exchange_rate=1.0,
            cny_amount=float(amount),
            dedup_key=m.expected_dedup_key,
            source="manual",
        )

    cf1 = _make_legacy_flow("cf_r02_1", "lx", "-30.00")
    cf2 = _make_legacy_flow("cf_r02_2", "sy", "20.00")
    cf3 = _make_legacy_flow("cf_r02_3", "lx", "-10.00")
    legacy_storage = _FakeLegacyFeishuStorage(
        holdings=[_cash_h("lx", 115.0), _cash_h("sy", 50.0)],
        flows=[cf1, cf2, cf3],
    )
    replace_calls: list[tuple[str, float]] = []
    orig_replace = legacy_storage.replace_holding

    def _tracked_replace(mutation_target):
        h = mutation_target.to_holding()
        replace_calls.append((h.account, float(h.quantity)))
        return orig_replace(mutation_target)

    legacy_storage.replace_holding = _tracked_replace
    comp = CompensationService(storage=legacy_storage, queue_file=comp_log)
    svc = CashFlowEffectService(
        storage=legacy_storage,
        store=eff_store,
        calendar=_OfflineCalendar(),
        compensation=comp,
    )

    # A1: Single-target 130 -> 100 (live=115), crash after comp.record before update_effect,
    # then comp.retry resolves task FIRST, then resume via resolve_legacy_applying + audit!
    src1 = svc.source_from_cash_flow(cf1)
    e1 = eff_store.create_version(
        source=src1,
        source_hash=compute_effect_source_hash(src1),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        e1["effect_id"],
        state="applying",
        fields={
            "before_json": [{"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "130.00"}],
            "targets_json": [CompensationService.serialize_holding(_cash_h("lx", 100.0))],
        },
        event_type="applying",
        expected_states={"pending"},
    )
    dry1 = svc.resolve_legacy_applying(
        e1["effect_id"],
        decision="mark_compensation_pending",
        reason="third balance 115",
        dry_run=True,
    )
    orig_update = eff_store.update_effect
    injected = {"boom": True}

    def _fail_once(*args, **kwargs):
        if injected["boom"]:
            injected["boom"] = False
            raise RuntimeError("simulated crash after compensation.record")
        return orig_update(*args, **kwargs)

    monkeypatch.setattr(eff_store, "update_effect", _fail_once)
    with pytest.raises(RuntimeError, match="simulated crash"):
        svc.resolve_legacy_applying(
            e1["effect_id"],
            decision="mark_compensation_pending",
            reason="third balance 115",
            observed_snapshot_digest=dry1["observed_snapshot_digest"],
            dry_run=False,
            confirm=True,
        )
    monkeypatch.setattr(eff_store, "update_effect", orig_update)

    # Crash left 1 supported task in JSONL and effect still applying with task_id=None
    tasks_e1 = [t for t in comp.list_tasks(include_resolved=True) if t.get("related_record_id") == e1["effect_id"]]
    assert len(tasks_e1) == 1
    assert tasks_e1[0]["supported"] is True
    t1_id = tasks_e1[0]["task_id"]
    assert eff_store.get_effect(e1["effect_id"])["state"] == "applying"
    assert eff_store.get_effect(e1["effect_id"])["compensation_task_id"] is None

    # Operator resolves compensation task FIRST -> lx moves 115 -> 100
    retry_t1 = comp.retry(t1_id, confirm=True)
    assert retry_t1["success"] is True
    assert replace_calls == [("lx", 100.0)]
    replace_calls.clear()

    # Now resume interrupted handoff via resolve_legacy_applying -> ZERO new tasks, ZERO holding writes!
    dry1_resume = svc.resolve_legacy_applying(
        e1["effect_id"],
        decision="mark_compensation_pending",
        reason="resume after comp resolved",
        dry_run=True,
    )
    assert dry1_resume["handoff_resume"] is True
    assert dry1_resume["existing_task_id"] == t1_id
    assert dry1_resume["existing_task_status"] == "RESOLVED"
    assert dry1_resume["allowed_decisions"] == ["mark_applied", "mark_compensation_pending"]

    resumed_e1 = svc.resolve_legacy_applying(
        e1["effect_id"],
        decision="mark_compensation_pending",
        reason="resume handoff link",
        observed_snapshot_digest=dry1_resume["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    assert resumed_e1["task_id"] == t1_id
    assert resumed_e1["handoff_resumed"] is True
    assert resumed_e1["effect"]["state"] == "compensation_pending"
    assert resumed_e1["effect"]["compensation_task_id"] == t1_id
    assert len([t for t in comp.list_tasks(include_resolved=True) if t.get("related_record_id") == e1["effect_id"]]) == 1
    assert replace_calls == []

    # Audit now cleanly finalizes compensation_pending -> applied with ZERO holding writes!
    audit_res = svc.audit()
    assert e1["effect_id"] in audit_res["finalized_compensations"]
    assert eff_store.get_effect(e1["effect_id"])["state"] == "applied"
    assert replace_calls == []

    # A2: Multi-target (lx 120->100 already reached, sy 50->70 pending), crash after record,
    # resume BEFORE comp.retry -> no duplicate task, retry skips already-reached lx=100!
    src2 = svc.source_from_cash_flow(cf2)
    e2 = eff_store.create_version(
        source=src2,
        source_hash=compute_effect_source_hash(src2),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        e2["effect_id"],
        state="applying",
        fields={
            "before_json": [
                {"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "120.00"},
                {"account": "sy", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "50.00"},
            ],
            "targets_json": [
                CompensationService.serialize_holding(_cash_h("lx", 100.0)),
                CompensationService.serialize_holding(_cash_h("sy", 70.0)),
            ],
        },
        event_type="applying",
        expected_states={"pending"},
    )
    dry2 = svc.resolve_legacy_applying(
        e2["effect_id"],
        decision="mark_compensation_pending",
        reason="partial multi-target",
        dry_run=True,
    )
    injected["boom"] = True
    monkeypatch.setattr(eff_store, "update_effect", _fail_once)
    with pytest.raises(RuntimeError, match="simulated crash"):
        svc.resolve_legacy_applying(
            e2["effect_id"],
            decision="mark_compensation_pending",
            reason="partial multi-target",
            observed_snapshot_digest=dry2["observed_snapshot_digest"],
            dry_run=False,
            confirm=True,
        )
    monkeypatch.setattr(eff_store, "update_effect", orig_update)

    resumed_e2 = svc.resolve_legacy_applying(
        e2["effect_id"],
        decision="mark_compensation_pending",
        reason="retry interrupted handoff",
        observed_snapshot_digest=dry2["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    assert resumed_e2["handoff_resumed"] is True
    assert len([t for t in comp.list_tasks(include_resolved=True) if t.get("related_record_id") == e2["effect_id"]]) == 1
    retry_e2 = svc.retry(e2["effect_id"], confirm=True)
    assert retry_e2["success"] is True
    assert retry_e2["effect"]["state"] == "applied"
    # Already-reached lx=100 was NEVER re-written; ONLY sy=70 was written!
    assert replace_calls == [("sy", 70.0)]

    # A3: Ambiguous / non-matching existing task MUST remain blocked!
    src3 = svc.source_from_cash_flow(cf3)
    e3 = eff_store.create_version(
        source=src3,
        source_hash=compute_effect_source_hash(src3),
        state="pending",
        mode="apply",
    )
    eff_store.update_effect(
        e3["effect_id"],
        state="applying",
        fields={
            "before_json": [{"account": "lx", "broker": "华泰", "asset_id": "CNY-CASH", "currency": "CNY", "quantity": "100.00"}],
            "targets_json": [CompensationService.serialize_holding(_cash_h("lx", 90.0))],
        },
        event_type="applying",
        expected_states={"pending"},
    )
    comp.record(
        operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
        account="lx",
        related_record_id=e3["effect_id"],
        payload={"targets": []},
        error="unrelated task without legacy_audit",
    )
    with pytest.raises(CashFlowEffectConflictError) as amb_err:
        svc.resolve_legacy_applying(
            e3["effect_id"],
            decision="mark_compensation_pending",
            reason="should fail on unrelated task",
            dry_run=True,
        )
    assert amb_err.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"

    # --- Part B: SQLite recover conflict handoff interrupted after record, before update_effect ---
    env = _isolated_env(tmp_path / "r02_sqlite", monkeypatch)
    st = env["storage"]
    es = env["eff_store"]
    esvc = env["eff_service"]
    api = env["api"]
    scomp = env["comp"]

    cf_sql = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-r02-sql",
        dry_run=False,
        confirm=True,
    )
    esql_id = cf_sql["effect"]["effect_id"]
    psql = api.preview_effect(esql_id, external_action="apply_delta")
    es.update_effect(
        esql_id,
        state="applying",
        fields={
            "confirmation_json": {
                "storage_backend": "sqlite",
                "sqlite_preconditions": psql["sqlite_preconditions"],
                "preview_hash": psql["preview_hash"],
                "external_action": "apply_delta",
                "historical_apply": False,
            }
        },
        event_type="applying",
        expected_states={"previewed"},
        expected_preview_hash=psql["preview_hash"],
    )
    # Concurrent insert triggers compensation_required conflict
    st.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="40.00",
        currency="CNY",
    )
    orig_sql_update = es.update_effect
    sql_boom = {"fail": True}

    def _sql_fail_once(*args, **kwargs):
        if sql_boom["fail"]:
            sql_boom["fail"] = False
            raise RuntimeError("simulated crash after sqlite conflict record")
        return orig_sql_update(*args, **kwargs)

    monkeypatch.setattr(es, "update_effect", _sql_fail_once)
    with pytest.raises(RuntimeError, match="simulated crash"):
        esvc.recover(esql_id, dry_run=False, confirm=True)
    monkeypatch.setattr(es, "update_effect", orig_sql_update)

    sql_tasks = [t for t in scomp.list_tasks(include_resolved=True) if t.get("related_record_id") == esql_id]
    assert len(sql_tasks) == 1
    assert sql_tasks[0]["supported"] is False
    assert es.get_effect(esql_id)["state"] == "applying"

    # Dry-run and confirm recover MUST reuse the single conflict task (NEVER create task #2!)
    dry_sql = esvc.recover(esql_id, dry_run=True)
    assert dry_sql["resolution"] == "compensation_required"
    assert dry_sql["handoff_resume"] is True
    assert dry_sql["existing_task_id"] == sql_tasks[0]["task_id"]

    rec_sql = esvc.recover(esql_id, dry_run=False, confirm=True)
    assert rec_sql["resolution"] == "compensation_required"
    assert rec_sql["task_id"] == sql_tasks[0]["task_id"]
    assert rec_sql["handoff_resumed"] is True
    assert es.get_effect(esql_id)["state"] == "compensation_pending"
    assert es.get_effect(esql_id)["compensation_task_id"] == sql_tasks[0]["task_id"]
    sql_tasks_after = [t for t in scomp.list_tasks(include_resolved=True) if t.get("related_record_id") == esql_id]
    assert len(sql_tasks_after) == 1
    assert sql_tasks_after[0]["supported"] is False
    # Protocol isolation preserved: auto retry/audit still refuse!
    assert scomp.retry(sql_tasks[0]["task_id"], confirm=True)["success"] is False
    assert esvc.retry(esql_id, confirm=True)["success"] is False
    assert esvc.audit()["finalized_compensations"] == []


def test_r05_same_record_new_version_reusing_claimed_futu_posting_rejected_before_applying(
    tmp_path, monkeypatch
):
    """R05 [Medium]: Reusing a claimed futu_posting on a different version of the SAME record_id is rejected 409 before applying."""
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    evidence = env["evidence"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    api = env["api"]
    comp = env["comp"]

    evidence.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-r05",
            "cash_read_started_at": "2026-07-26T12:00:00+08:00",
            "observed_at_utc": "2026-07-26T04:00:05Z",
        },
    )
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="500.00",
        currency="CNY",
    )

    # v1: IBKR +40 confirmed
    cf = api.create_cash_flow(
        account="lx",
        broker="IBKR",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-r05-1",
        dry_run=False,
        confirm=True,
    )
    rid = cf["record_id"]
    e1 = cf["effect"]["effect_id"]
    p1 = api.preview_effect(e1, external_action="apply_delta")
    api.confirm_effect(e1, preview_hash=p1["preview_hash"], external_action="apply_delta", confirm=True)
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="IBKR", asset_id="CNY-CASH"
    )["quantity"] == Decimal("40")

    # v2: Correct broker to 富途, confirm compound with posting F1
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("UPDATE cash_flow SET broker = '富途', dedup_key = NULL WHERE record_id = ?", (rid,))
    storage.reconcile_cash_flows(record_id=rid, dry_run=False)
    eff_service.scan()
    e2 = eff_store.get_latest_for_record(rid, effect_kind="cash_flow")["effect_id"]
    f1 = {"reference": "F1", "posted_at": "2026-07-26T09:00:00+08:00"}
    p2 = api.preview_effect(e2, external_action="apply_delta", futu_posting=f1)
    api.confirm_effect(
        e2,
        preview_hash=p2["preview_hash"],
        external_action="apply_delta",
        futu_posting=f1,
        confirm=True,
    )
    # Original v2 terminal replay with F1 remains idempotent!
    rep2 = api.confirm_effect(
        e2,
        preview_hash=p2["preview_hash"],
        external_action="apply_delta",
        futu_posting=f1,
        confirm=True,
    )
    assert rep2["idempotent_replay"] is True

    # v3: Correct broker back to IBKR; reusing F1 MUST fail 409 FUTU_POSTING_ALREADY_CLAIMED at preview (NO compensation!)
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("UPDATE cash_flow SET broker = 'IBKR', dedup_key = NULL WHERE record_id = ?", (rid,))
    storage.reconcile_cash_flows(record_id=rid, dry_run=False)
    eff_service.scan()
    e3 = eff_store.get_latest_for_record(rid, effect_kind="cash_flow")["effect_id"]

    with pytest.raises(CashFlowEffectConflictError) as err_f1:
        api.preview_effect(e3, external_action="apply_delta", futu_posting=f1)
    assert err_f1.value.code == "FUTU_POSTING_ALREADY_CLAIMED"
    assert err_f1.value.status_code == 409
    assert eff_store.get_effect(e3)["state"] == "blocked"
    assert eff_store.get_effect(e3)["compensation_task_id"] is None
    assert comp.list_tasks(include_resolved=True) == []

    # Switching to fresh posting F2 succeeds cleanly!
    f2 = {"reference": "F2", "posted_at": "2026-07-26T10:00:00+08:00"}
    p3 = api.preview_effect(e3, external_action="apply_delta", futu_posting=f2)
    c3 = api.confirm_effect(
        e3,
        preview_hash=p3["preview_hash"],
        external_action="apply_delta",
        futu_posting=f2,
        confirm=True,
    )
    assert c3["success"] is True
    assert c3["effect"]["state"] == "applied"
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="IBKR", asset_id="CNY-CASH"
    )["quantity"] == Decimal("40")
    assert comp.list_tasks(include_resolved=True) == []


def test_r06_legacy_cli_auto_action_replay_and_pure_manual_extra_futu_posting_rejected(
    tmp_path, monkeypatch
):
    """R06 [Medium]: Legacy CLI auto-detected action replays idempotently; pure manual rejects extra futu_posting up front."""
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    evidence = env["evidence"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    api = env["api"]

    evidence.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-r06",
            "cash_read_started_at": "2026-07-26T12:00:00+08:00",
            "observed_at_utc": "2026-07-26T04:00:05Z",
        },
    )
    # Seed manual balance 100 and confirm baseline fingerprint so legacy CLI can auto-detect apply_delta
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
    )
    eff_service.scan()
    h0 = storage.get_holding_fresh("CNY-CASH", "lx", "华泰")
    eff_store.confirm_fingerprint(
        holding_identity=eff_service._identity("CNY-CASH", "lx", "华泰"),
        holding_record_id=h0.record_id,
        amount="100.00",
        confirmation_hash=eff_service._holding_hash(h0),
        effect_id="seed_r06",
    )

    # Part 1: Legacy CLI omits external_action on BOTH preview and confirm -> exact retry MUST succeed!
    cf1 = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-r06-cli",
        dry_run=False,
        confirm=True,
    )
    e1 = cf1["effect"]["effect_id"]
    p1 = eff_service.preview(e1)  # require_explicit_manual_action=False, external_action=None
    assert p1["external_action"] == "apply_delta"
    c1 = eff_service.confirm(e1, preview_hash=p1["preview_hash"], confirm=True)
    assert c1["success"] is True
    assert c1["idempotent_replay"] is False
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("140")

    # Exact legacy CLI retry (external_action=None) -> idempotent_replay=True!
    c1_retry = eff_service.confirm(e1, preview_hash=p1["preview_hash"], confirm=True)
    assert c1_retry["success"] is True
    assert c1_retry["idempotent_replay"] is True
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    )["quantity"] == Decimal("140")

    # Wrong/different parameters STILL rejected with EFFECT_ALREADY_FINALIZED
    with pytest.raises(CashFlowEffectConflictError) as opp_err:
        eff_service.confirm(
            e1,
            preview_hash=p1["preview_hash"],
            external_action="already_reflected",
            confirm=True,
        )
    assert opp_err.value.code == "EFFECT_ALREADY_FINALIZED"
    # New strict API with omitted external_action still rejected!
    with pytest.raises(CashFlowEffectConflictError) as strict_err:
        api.confirm_effect(e1, preview_hash=p1["preview_hash"], confirm=True)
    assert strict_err.value.code == "EFFECT_ALREADY_FINALIZED"

    # Backward compatibility: legacy confirmation record lacking requested_external_action key
    eff_row = eff_store.get_effect(e1)
    old_conf = dict(eff_row["confirmation"])
    old_conf.pop("requested_external_action", None)
    eff_store.update_effect(
        e1,
        fields={"confirmation_json": old_conf},
        event_type="test_backcompat",
        expected_states={"applied"},
    )
    c1_backcompat = eff_service.confirm(e1, preview_hash=p1["preview_hash"], confirm=True)
    assert c1_backcompat["idempotent_replay"] is True

    # Part 2: Pure manual effect with extra futu_posting MUST be rejected up front on preview & confirm!
    cf2 = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="25.00",
        currency="CNY",
        client_request_id="req-r06-manual-posting",
        dry_run=False,
        confirm=True,
    )
    e2 = cf2["effect"]["effect_id"]
    extra_posting = {"reference": "FT-EXTRA-1", "posted_at": "2026-07-26T09:00:00+08:00"}

    with pytest.raises(ValueError, match="does not accept futu_posting"):
        api.preview_effect(e2, external_action="apply_delta", futu_posting=extra_posting)

    p2_clean = api.preview_effect(e2, external_action="apply_delta")
    with pytest.raises(ValueError, match="does not accept futu_posting"):
        api.confirm_effect(
            e2,
            preview_hash=p2_clean["preview_hash"],
            external_action="apply_delta",
            futu_posting=extra_posting,
            confirm=True,
        )
    assert eff_store.get_effect(e2)["state"] == "previewed"

    # Valid confirm without futu_posting succeeds and replays idempotently
    c2 = api.confirm_effect(
        e2,
        preview_hash=p2_clean["preview_hash"],
        external_action="apply_delta",
        confirm=True,
    )
    assert c2["success"] is True
    c2_rep = api.confirm_effect(
        e2,
        preview_hash=p2_clean["preview_hash"],
        external_action="apply_delta",
        confirm=True,
    )
    assert c2_rep["idempotent_replay"] is True


def test_r06_historical_cross_cutover_futu_correction_preserves_posting_replay_and_blocks_reuse(
    tmp_path, monkeypatch
):
    """Finding 01 / R06: Applied manual flow corrected to pre-cutover Futu (record_only) preserves futu_posting, replays idempotently, and blocks F1 reuse by another record."""
    env = _isolated_env(tmp_path, monkeypatch)
    storage = env["storage"]
    evidence = env["evidence"]
    eff_store = env["eff_store"]
    eff_service = env["eff_service"]
    api = env["api"]

    evidence.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-r06-hist",
            "cash_read_started_at": "2026-07-26T12:00:00+08:00",
            "observed_at_utc": "2026-07-26T04:00:05Z",
        },
    )
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="500.00",
        currency="CNY",
    )

    # v1: post-cutover IBKR +40 applied
    cf1 = api.create_cash_flow(
        account="lx",
        broker="IBKR",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-r06-hist-v1",
        dry_run=False,
        confirm=True,
    )
    rid = cf1["record_id"]
    e1 = cf1["effect"]["effect_id"]
    p1 = api.preview_effect(e1, external_action="apply_delta")
    api.confirm_effect(
        e1,
        preview_hash=p1["preview_hash"],
        external_action="apply_delta",
        confirm=True,
    )
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="IBKR", asset_id="CNY-CASH"
    )["quantity"] == Decimal("40")

    # v2: simultaneously correct broker -> 富途 and flow_date -> 2026-06-26 (< cutover 2026-07-01)
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            "UPDATE cash_flow SET broker = '富途', flow_date = '2026-06-26', dedup_key = NULL WHERE record_id = ?",
            (rid,),
        )
    storage.reconcile_cash_flows(record_id=rid, dry_run=False)
    eff_service.scan()
    e2_row = eff_store.get_latest_for_record(rid, effect_kind="cash_flow")
    e2 = e2_row["effect_id"]
    assert e2_row["mode"] == "record_only"

    f1 = {"reference": "F1", "posted_at": "2026-06-26T09:00:00+08:00"}
    p2 = api.preview_effect(e2, external_action="apply_delta", futu_posting=f1)
    assert p2["mode"] == "record_only"
    assert p2["targets"] == []
    assert p2["external_action"] == "apply_delta"
    assert p2["compound_cross_broker"] is True
    assert p2["futu_posting"]["reference"] == "F1"
    assert p2["hash_payload"]["futu_posting"]["reference"] == "F1"
    assert p2["hash_payload"]["external_action"] == "apply_delta"

    c2 = api.confirm_effect(
        e2,
        preview_hash=p2["preview_hash"],
        external_action="apply_delta",
        futu_posting=f1,
        confirm=True,
    )
    assert c2["success"] is True
    assert c2["idempotent_replay"] is False
    assert c2["effect"]["state"] == "record_only"
    assert c2["effect"]["confirmation"]["futu_posting"]["reference"] == "F1"
    assert c2["effect"]["confirmation"]["external_action"] == "apply_delta"
    assert c2["effect"]["confirmation"]["requested_external_action"] == "apply_delta"
    # Zero duplicate balance mutation (IBKR stays 40, Futu stays 500)
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="IBKR", asset_id="CNY-CASH"
    )["quantity"] == Decimal("40")
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="富途", asset_id="CNY-CASH"
    )["quantity"] == Decimal("500")

    # Exact retry is strictly idempotent
    c2_retry = api.confirm_effect(
        e2,
        preview_hash=p2["preview_hash"],
        external_action="apply_delta",
        futu_posting=f1,
        confirm=True,
    )
    assert c2_retry["success"] is True
    assert c2_retry["already_applied"] is True
    assert c2_retry["idempotent_replay"] is True

    # Altered parameters on terminal replay are still rejected with 409 EFFECT_ALREADY_FINALIZED
    for bad_kwargs in (
        {"external_action": "apply_delta", "futu_posting": None},
        {
            "external_action": "apply_delta",
            "futu_posting": {"reference": "F2", "posted_at": "2026-06-26T09:00:00+08:00"},
        },
        {"external_action": "already_reflected", "futu_posting": f1},
        {"external_action": "apply_delta", "futu_posting": f1, "historical_apply": True},
    ):
        with pytest.raises(CashFlowEffectConflictError) as replay_err:
            api.confirm_effect(
                e2,
                preview_hash=p2["preview_hash"],
                confirm=True,
                **bad_kwargs,
            )
        assert replay_err.value.code == "EFFECT_ALREADY_FINALIZED"

    # Another cash flow CANNOT reuse F1!
    cf_other = api.create_cash_flow(
        account="lx",
        broker="富途",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-r06-hist-other",
        dry_run=False,
        confirm=True,
    )
    e_other = cf_other["effect"]["effect_id"]
    with pytest.raises(CashFlowEffectConflictError) as reuse_err:
        api.preview_effect(e_other, futu_posting=f1)
    assert reuse_err.value.code == "FUTU_POSTING_ALREADY_CLAIMED"
    assert reuse_err.value.status_code == 409

    # Fresh posting F2 succeeds on the other record
    f2 = {"reference": "F2", "posted_at": "2026-07-26T09:30:00+08:00"}
    p_other = api.preview_effect(e_other, futu_posting=f2)
    c_other = api.confirm_effect(
        e_other,
        preview_hash=p_other["preview_hash"],
        futu_posting=f2,
        confirm=True,
    )
    assert c_other["success"] is True
    assert c_other["effect"]["state"] == "record_only"

    # Ordinary historical manual baseline record_only continues zero-write behavior
    cf_hist_manual = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-06-20",
        amount="30.00",
        currency="CNY",
        client_request_id="req-r06-hist-manual",
        dry_run=False,
        confirm=True,
    )
    e_hm = cf_hist_manual["effect"]["effect_id"]
    p_hm = eff_service.preview(e_hm)
    assert p_hm["mode"] == "record_only"
    assert "futu_posting" not in p_hm
    assert "external_action" not in p_hm
    c_hm = eff_service.confirm(e_hm, preview_hash=p_hm["preview_hash"], confirm=True)
    assert c_hm["effect"]["state"] == "record_only"
    assert storage.holdings.find_holding_decimal_row(
        account="lx", broker="华泰", asset_id="CNY-CASH"
    ) is None


def test_r02_legacy_feishu_normal_confirm_interrupted_handoff_resume_and_isolation(
    tmp_path, monkeypatch
):
    """Finding 02 / R02: Normal legacy Feishu cross-account confirm failure interrupted after compensation.record resumes cleanly (both pending and pre-resolved), skips already-reached targets, clears Phase 0, and rejects mismatched/multi/SQLite tasks."""
    from src.maintenance.sqlite_migration import _audit_local_workflow_state

    data_dir = tmp_path / "r02_normal_feishu"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: "2026-07-01" if key == "cash_flow.effects.cutover_date" else default,
    )

    eff_db = data_dir / "cash_flow_effects.sqlite3"
    eff_store = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=eff_db,
    )
    comp_log = data_dir / "compensation_tasks.jsonl"

    def _make_flow(rid: str, account: str, amount: str) -> CashFlow:
        m = ManualCashFlowFacts.require(
            RawCashFlowRecord(
                record_id=rid,
                raw_fields={
                    "flow_date": date(2026, 7, 26),
                    "account": account,
                    "broker": "华泰",
                    "amount": Decimal(amount),
                    "currency": "CNY",
                },
                source="feishu",
            )
        )
        return CashFlow(
            record_id=rid,
            flow_date=date(2026, 7, 26),
            account=account,
            broker="华泰",
            amount=float(amount),
            currency="CNY",
            flow_type=m.expected_flow_type,
            exchange_rate=1.0,
            cny_amount=float(amount),
            dedup_key=m.expected_dedup_key,
            source="manual",
        )

    class _FailOnceAccountStorage(_FakeLegacyFeishuStorage):
        def __init__(self, *, fail_account: str, holdings: list[Holding], flows: list[CashFlow]):
            super().__init__(holdings=holdings, flows=flows)
            self._fail_account = fail_account
            self._armed = False

        def arm_fail_once(self) -> None:
            self._armed = True

        def replace_holding(self, mutation_target):
            h = mutation_target.to_holding()
            if self._armed and h.account == self._fail_account:
                self._armed = False
                raise RuntimeError(f"simulated write failure on {self._fail_account}")
            return super().replace_holding(mutation_target)

    # --- Case 1: Normal confirm fails on 2nd target (sy), crashes BEFORE compensation_created update,
    # operator resolves task via comp.retry FIRST -> (100, 70), then resumes via resolve_legacy_applying ---
    flow1 = _make_flow("cf_norm_1", "lx", "20.00")
    storage1 = _FailOnceAccountStorage(
        fail_account="sy",
        holdings=[_cash_h("lx", 100.0), _cash_h("sy", 50.0)],
        flows=[flow1],
    )
    comp1 = CompensationService(storage=storage1, queue_file=comp_log)
    svc1 = CashFlowEffectService(
        storage=storage1,
        store=eff_store,
        calendar=_OfflineCalendar(),
        compensation=comp1,
    )
    svc1.initialize_fingerprints()
    svc1.scan()
    e1_v1 = eff_store.get_latest_for_record("cf_norm_1")["effect_id"]
    p1_v1 = svc1.preview(e1_v1, external_action="apply_delta")
    svc1.confirm(e1_v1, preview_hash=p1_v1["preview_hash"], external_action="apply_delta", confirm=True)
    assert storage1.get_holding_fresh("CNY-CASH", "lx", "华泰").quantity == 120.0

    # Correct flow1 account lx -> sy (targets: lx 120->100, sy 50->70)
    flow1_v2 = _make_flow("cf_norm_1", "sy", "20.00")
    storage1._flows = [flow1_v2]
    svc1.scan()
    e1_v2 = eff_store.get_latest_for_record("cf_norm_1")["effect_id"]
    p1_v2 = svc1.preview(e1_v2, external_action="apply_delta")

    storage1.write_calls.clear()
    storage1.arm_fail_once()
    orig_update = eff_store.update_effect

    def _crash_on_comp_created(effect_id, **kwargs):
        if kwargs.get("event_type") == "compensation_created":
            raise RuntimeError("simulated crash before compensation_created link")
        return orig_update(effect_id, **kwargs)

    monkeypatch.setattr(eff_store, "update_effect", _crash_on_comp_created)
    with pytest.raises(RuntimeError, match="simulated crash before compensation_created"):
        svc1.confirm(e1_v2, preview_hash=p1_v2["preview_hash"], external_action="apply_delta", confirm=True)
    monkeypatch.setattr(eff_store, "update_effect", orig_update)

    # State after crash: lx=100, sy=50; effect=applying, task_id=None; 1 supported task persisted
    assert storage1.get_holding_fresh("CNY-CASH", "lx", "华泰").quantity == 100.0
    assert storage1.get_holding_fresh("CNY-CASH", "sy", "华泰").quantity == 50.0
    assert eff_store.get_effect(e1_v2)["state"] == "applying"
    assert eff_store.get_effect(e1_v2)["compensation_task_id"] is None
    tasks_v2 = [t for t in comp1.list_tasks(include_resolved=True) if t.get("related_record_id") == e1_v2]
    assert len(tasks_v2) == 1
    assert tasks_v2[0]["supported"] is True
    assert tasks_v2[0]["payload"]["handoff_source"] == "confirm_apply_failed"
    t1_id = tasks_v2[0]["task_id"]

    # Phase 0 audit currently blocks on applying effect & pending compensation task
    phase0_before, _ = _audit_local_workflow_state(
        data_dir=data_dir,
        effects_db_path=eff_db,
        compensation_log_paths=[comp_log],
    )
    assert any(b["code"] == "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" for b in phase0_before)

    # Dry-run at (100, 50) recognizes interrupted normal confirm task & only allows mark_compensation_pending
    dry_pending = svc1.resolve_legacy_applying(
        e1_v2,
        decision="mark_compensation_pending",
        reason="inspect interrupted normal confirm",
        dry_run=True,
    )
    assert dry_pending["handoff_resume"] is True
    assert dry_pending["existing_task_id"] == t1_id
    assert dry_pending["existing_task_status"] == "PENDING"
    assert dry_pending["allowed_decisions"] == ["mark_compensation_pending"]

    # Operator resolves compensation task via normal comp.retry FIRST -> only sy=70 written (lx=100 skipped!)
    storage1.write_calls.clear()
    retry_res = comp1.retry(t1_id, confirm=True)
    assert retry_res["success"] is True
    assert storage1.write_calls == [("sy", "华泰", "CNY-CASH", 70.0)]
    storage1.write_calls.clear()

    # Now resolve_legacy_applying sees RESOLVED task + (100, 70) and allows mark_applied or mark_compensation_pending
    dry_resolved = svc1.resolve_legacy_applying(
        e1_v2,
        decision="mark_applied",
        reason="finalize after comp resolved",
        dry_run=True,
    )
    assert dry_resolved["handoff_resume"] is True
    assert dry_resolved["existing_task_id"] == t1_id
    assert dry_resolved["existing_task_status"] == "RESOLVED"
    assert dry_resolved["allowed_decisions"] == ["mark_applied", "mark_compensation_pending"]

    finalized1 = svc1.resolve_legacy_applying(
        e1_v2,
        decision="mark_applied",
        reason="finalize after comp resolved",
        observed_snapshot_digest=dry_resolved["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    assert finalized1["applied"] is True
    assert finalized1["handoff_resumed"] is True
    assert finalized1["task_id"] == t1_id
    assert finalized1["effect"]["state"] == "applied"
    assert finalized1["effect"]["compensation_task_id"] == t1_id
    assert storage1.write_calls == []
    assert len([t for t in comp1.list_tasks(include_resolved=True) if t.get("related_record_id") == e1_v2]) == 1

    # Phase 0 audit now passes with zero blockers!
    phase0_after, _ = _audit_local_workflow_state(
        data_dir=data_dir,
        effects_db_path=eff_db,
        compensation_log_paths=[comp_log],
    )
    assert phase0_after == []

    # --- Case 2: Pending old-format normal confirm task (payload={"targets": ...} only, NO handoff_source/legacy_audit)
    # linked first via resolve_legacy_applying -> mark_compensation_pending, then svc.retry skips lx=100 & writes sy=70 ---
    data_dir2 = tmp_path / "r02_normal_feishu_pending"
    data_dir2.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir2)
    eff_store2 = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir2 / "cash_flow_effects.sqlite3",
    )
    comp2_log = data_dir2 / "compensation_tasks.jsonl"
    flow2 = _make_flow("cf_norm_2", "lx", "20.00")
    storage2 = _FailOnceAccountStorage(
        fail_account="sy",
        holdings=[_cash_h("lx", 100.0), _cash_h("sy", 50.0)],
        flows=[flow2],
    )
    comp2 = CompensationService(storage=storage2, queue_file=comp2_log)
    svc2 = CashFlowEffectService(
        storage=storage2,
        store=eff_store2,
        calendar=_OfflineCalendar(),
        compensation=comp2,
    )
    svc2.initialize_fingerprints()
    svc2.scan()
    e2_v1 = eff_store2.get_latest_for_record("cf_norm_2")["effect_id"]
    p2_v1 = svc2.preview(e2_v1, external_action="apply_delta")
    svc2.confirm(e2_v1, preview_hash=p2_v1["preview_hash"], external_action="apply_delta", confirm=True)

    storage2._flows = [_make_flow("cf_norm_2", "sy", "20.00")]
    svc2.scan()
    e2_v2 = eff_store2.get_latest_for_record("cf_norm_2")["effect_id"]
    p2_v2 = svc2.preview(e2_v2, external_action="apply_delta")

    storage2.arm_fail_once()
    orig_update2 = eff_store2.update_effect
    orig_record2 = comp2.record

    def _record_legacy_bare_targets(*, operation_type, account, related_record_id, payload, error):
        # Simulate pre-fix on-disk normal confirm task whose payload only had {"targets": ...}
        return orig_record2(
            operation_type=operation_type,
            account=account,
            related_record_id=related_record_id,
            payload={"targets": payload["targets"]},
            error=error,
        )

    def _crash2(effect_id, **kwargs):
        if kwargs.get("event_type") == "compensation_created":
            raise RuntimeError("simulated crash 2")
        return orig_update2(effect_id, **kwargs)

    monkeypatch.setattr(comp2, "record", _record_legacy_bare_targets)
    monkeypatch.setattr(eff_store2, "update_effect", _crash2)
    with pytest.raises(RuntimeError, match="simulated crash 2"):
        svc2.confirm(e2_v2, preview_hash=p2_v2["preview_hash"], external_action="apply_delta", confirm=True)
    monkeypatch.setattr(comp2, "record", orig_record2)
    monkeypatch.setattr(eff_store2, "update_effect", orig_update2)

    t2_list = [t for t in comp2.list_tasks(include_resolved=True) if t.get("related_record_id") == e2_v2]
    assert len(t2_list) == 1
    assert set(t2_list[0]["payload"].keys()) == {"targets"}
    t2_id = t2_list[0]["task_id"]

    dry2 = svc2.resolve_legacy_applying(
        e2_v2,
        decision="mark_compensation_pending",
        reason="link legacy bare normal confirm task",
        dry_run=True,
    )
    assert dry2["handoff_resume"] is True
    assert dry2["existing_task_id"] == t2_id
    assert dry2["allowed_decisions"] == ["mark_compensation_pending"]

    storage2.write_calls.clear()
    linked2 = svc2.resolve_legacy_applying(
        e2_v2,
        decision="mark_compensation_pending",
        reason="link legacy bare normal confirm task",
        observed_snapshot_digest=dry2["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    assert linked2["handoff_resumed"] is True
    assert linked2["task_id"] == t2_id
    assert linked2["effect"]["state"] == "compensation_pending"
    assert len([t for t in comp2.list_tasks(include_resolved=True) if t.get("related_record_id") == e2_v2]) == 1
    assert storage2.write_calls == []

    # Retry completes ONLY sy=70 (never re-writes already-reached lx=100) and advances effect -> applied
    retried2 = svc2.retry(e2_v2, confirm=True)
    assert retried2["success"] is True
    assert retried2["effect"]["state"] == "applied"
    assert storage2.write_calls == [("sy", "华泰", "CNY-CASH", 70.0)]
    assert svc2.audit()["blocker_count"] == 0

    # --- Case 3: Negative guards — target mismatch, before mismatch, duplicate tasks, and SQLite isolation ---
    data_dir3 = tmp_path / "r02_normal_feishu_guards"
    data_dir3.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir3)
    eff_store3 = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir3 / "cash_flow_effects.sqlite3",
    )
    comp3 = CompensationService(storage=storage2, queue_file=data_dir3 / "compensation_tasks.jsonl")
    svc3 = CashFlowEffectService(
        storage=storage2,
        store=eff_store3,
        calendar=_OfflineCalendar(),
        compensation=comp3,
    )

    def _seed_applying(rid: str, *, before_qty: str, target_qty: str, storage_backend: str | None = None) -> str:
        f = _make_flow(rid, "lx", "10.00")
        src = svc3.source_from_cash_flow(f)
        e = eff_store3.create_version(
            source=src,
            source_hash=compute_effect_source_hash(src),
            state="pending",
            mode="apply",
        )
        conf = {"preview_hash": f"ph_{rid}"}
        if storage_backend is not None:
            conf["storage_backend"] = storage_backend
        eff_store3.update_effect(
            e["effect_id"],
            state="applying",
            fields={
                "preview_hash": f"ph_{rid}",
                "before_json": [{
                    "record_id": "rec_lx_cash",
                    "asset_id": "CNY-CASH",
                    "account": "lx",
                    "broker": "华泰",
                    "quantity": before_qty,
                }],
                "targets_json": [CompensationService.serialize_holding(_cash_h("lx", float(target_qty)))],
                "confirmation_json": conf,
            },
            event_type="applying",
            expected_states={"pending"},
        )
        return e["effect_id"]

    from src.domain.holding_mutations import HoldingTarget

    def _spec(before_qty: float, target_qty: float) -> dict:
        b = _cash_h("lx", before_qty)
        t = _cash_h("lx", target_qty)
        m = HoldingTarget.from_holdings(base=b, target=t, owned_fields={"quantity"})
        return {
            "type": "CASH_TARGET_SET",
            "identity": {"asset_id": "CNY-CASH", "account": "lx", "broker": "华泰"},
            "before": CompensationService.serialize_holding(b),
            "target": CompensationService.serialize_holding(t),
            "mutation": m.to_payload(),
        }

    # 3a: Target quantity mismatch -> rejected
    e_bad_tgt = _seed_applying("cf_guard_tgt", before_qty="100.00", target_qty="110.00")
    comp3.record(
        operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
        account="lx",
        related_record_id=e_bad_tgt,
        payload={"targets": [_spec(100.0, 115.0)]},
        error="wrong target",
    )
    with pytest.raises(CashFlowEffectConflictError) as err_tgt:
        svc3.resolve_legacy_applying(e_bad_tgt, decision="mark_compensation_pending", reason="check", dry_run=True)
    assert err_tgt.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"

    # 3b: Before quantity mismatch -> rejected
    e_bad_bef = _seed_applying("cf_guard_bef", before_qty="100.00", target_qty="110.00")
    comp3.record(
        operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
        account="lx",
        related_record_id=e_bad_bef,
        payload={"targets": [_spec(95.0, 110.0)]},
        error="wrong before",
    )
    with pytest.raises(CashFlowEffectConflictError) as err_bef:
        svc3.resolve_legacy_applying(e_bad_bef, decision="mark_compensation_pending", reason="check", dry_run=True)
    assert err_bef.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"

    # 3c: Multiple tasks for same effect -> rejected
    e_multi = _seed_applying("cf_guard_multi", before_qty="100.00", target_qty="110.00")
    for idx in range(2):
        comp3.record(
            operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
            account="lx",
            related_record_id=e_multi,
            payload={"targets": [_spec(100.0, 110.0)]},
            error=f"dup {idx}",
        )
    with pytest.raises(CashFlowEffectConflictError) as err_multi:
        svc3.resolve_legacy_applying(e_multi, decision="mark_compensation_pending", reason="check", dry_run=True)
    assert err_multi.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"

    # 3d: SQLite protocol effect or cross-protocol payload -> strictly rejected!
    e_sqlite = _seed_applying("cf_guard_sql", before_qty="100.00", target_qty="110.00", storage_backend="sqlite")
    comp3.record(
        operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
        account="lx",
        related_record_id=e_sqlite,
        payload={"targets": [_spec(100.0, 110.0)]},
        error="sqlite effect",
    )
    with pytest.raises(CashFlowEffectConflictError) as err_sql:
        svc3.resolve_legacy_applying(e_sqlite, decision="mark_compensation_pending", reason="check", dry_run=True)
    assert err_sql.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"

    e_cross = _seed_applying("cf_guard_cross", before_qty="100.00", target_qty="110.00")
    t_cross = comp3.record(
        operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
        account="lx",
        related_record_id=e_cross,
        payload={"preconditions": [], "targets": [_spec(100.0, 110.0)]},
        error="cross protocol payload",
    )
    storage2.write_calls.clear()
    with pytest.raises(CashFlowEffectConflictError) as err_cross:
        svc3.resolve_legacy_applying(e_cross, decision="mark_compensation_pending", reason="check", dry_run=True)
    assert err_cross.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"
    # Same protocol boundary MUST hold on direct CompensationService.retry (pm compensation retry):
    cross_loaded = comp3.get_task(t_cross.task_id)
    assert cross_loaded is not None and cross_loaded["supported"] is False
    cross_retry = comp3.retry(t_cross.task_id, confirm=True)
    assert cross_retry["success"] is False
    assert cross_retry["supported"] is False
    assert storage2.write_calls == []
    assert storage2.get_holding_fresh("CNY-CASH", "lx", "华泰").quantity == 100.0
    e_cross_after = eff_store3.get_effect(e_cross)
    assert e_cross_after["state"] == "applying"
    assert e_cross_after["compensation_task_id"] is None

    # 3e: Pre-fix SQLite bare {"targets": [...]} task carrying base_row_version / base_exact_digest
    # inside target.mutation (from a real SQLite holding row) MUST be rejected by BOTH
    # Feishu resolve_legacy_applying AND direct CompensationService.retry, with zero writes,
    # no task link, and Phase 0 local workflow audit still blocked!
    from src.storage.sqlite import SqliteStorage

    sqlite_dir = tmp_path / "r02_legacy_sqlite_bare"
    sqlite_dir.mkdir(parents=True, exist_ok=True)
    sqlite_storage = SqliteStorage(
        db_path=sqlite_dir / "portfolio.sqlite3",
        auto_initialize=True,
    )
    sqlite_storage.accounts.create_account(account_id="lx", display_name="lx", sync_mode="manual")
    sqlite_storage.holdings.create_holding_decimal(
        account="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity=Decimal("100.00"),
        currency="CNY",
        record_id="rec_lx_cash",
        data_source="manual",
    )
    sqlite_before = sqlite_storage.get_holding_fresh("CNY-CASH", "lx", "华泰")
    assert sqlite_before is not None
    sqlite_target = sqlite_before.model_copy(update={"quantity": Decimal("110.00")})
    sqlite_mutation = HoldingTarget.from_holdings(
        base=sqlite_before,
        target=sqlite_target,
        owned_fields={"quantity"},
    )
    sqlite_mutation_payload = sqlite_mutation.to_payload()
    assert sqlite_mutation_payload.get("base_row_version") == 1
    assert sqlite_mutation_payload.get("base_exact_digest")

    # Isolated Feishu surrogate with matching record_id, balance=100, and identical plain base_digest
    data_dir4 = tmp_path / "r02_legacy_sqlite_on_feishu"
    data_dir4.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir4)
    eff_store4 = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir4 / "cash_flow_effects.sqlite3",
    )
    feishu_surrogate_row = Holding(
        record_id=sqlite_before.record_id,
        asset_id=sqlite_before.asset_id,
        asset_name=sqlite_before.asset_name,
        asset_type=sqlite_before.asset_type,
        account=sqlite_before.account,
        broker=sqlite_before.broker,
        quantity=100.0,
        currency=sqlite_before.currency,
        asset_class=sqlite_before.asset_class,
        industry=sqlite_before.industry,
        tag=list(sqlite_before.tag),
        created_at=sqlite_before.created_at,
        updated_at=sqlite_before.updated_at,
    )
    f4 = _make_flow("cf_legacy_sqlite_bare", "lx", "10.00")
    storage4 = _FakeLegacyFeishuStorage([feishu_surrogate_row], [f4])
    comp4 = CompensationService(storage=storage4, queue_file=data_dir4 / "compensation_tasks.jsonl")
    svc4 = CashFlowEffectService(
        storage=storage4,
        store=eff_store4,
        calendar=_OfflineCalendar(),
        compensation=comp4,
    )
    src4 = svc4.source_from_cash_flow(f4)
    e4_rec = eff_store4.create_version(
        source=src4,
        source_hash=compute_effect_source_hash(src4),
        state="pending",
        mode="apply",
    )
    e4_id = e4_rec["effect_id"]
    eff_store4.update_effect(
        e4_id,
        state="applying",
        fields={
            "preview_hash": "ph_legacy_sqlite_bare",
            "before_json": [{
                "record_id": sqlite_before.record_id,
                "asset_id": "CNY-CASH",
                "account": "lx",
                "broker": "华泰",
                "quantity": "100.00",
            }],
            "targets_json": [CompensationService.serialize_holding(sqlite_target)],
            "confirmation_json": {"preview_hash": "ph_legacy_sqlite_bare"},
        },
        event_type="applying",
        expected_states={"pending"},
    )
    t_sqlite_bare = comp4.record(
        operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
        account="lx",
        related_record_id=e4_id,
        payload={
            "targets": [{
                "type": "CASH_TARGET_SET",
                "identity": {"asset_id": "CNY-CASH", "account": "lx", "broker": "华泰"},
                "before": CompensationService.serialize_holding(sqlite_before),
                "target": CompensationService.serialize_holding(sqlite_target),
                "mutation": sqlite_mutation_payload,
            }],
        },
        error="simulated pre-fix sqlite apply failure",
    )
    bare_loaded = comp4.get_task(t_sqlite_bare.task_id)
    assert bare_loaded is not None
    assert bare_loaded["supported"] is False

    # Direct generic compensation retry MUST refuse with zero writes
    bare_comp_retry = comp4.retry(t_sqlite_bare.task_id, confirm=True)
    assert bare_comp_retry["success"] is False
    assert bare_comp_retry["supported"] is False
    assert storage4.write_calls == []
    assert storage4.get_holding_fresh("CNY-CASH", "lx", "华泰").quantity == 100.0

    # Feishu resolve_legacy_applying (dry_run and live) MUST refuse with zero writes and no link
    for dry_flag, conf_flag in ((True, False), (False, True)):
        with pytest.raises(CashFlowEffectConflictError) as err_bare_sql:
            svc4.resolve_legacy_applying(
                e4_id,
                decision="mark_compensation_pending",
                reason="attempt cross-protocol handoff",
                dry_run=dry_flag,
                confirm=conf_flag,
            )
        assert err_bare_sql.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"
    assert storage4.write_calls == []
    assert storage4.get_holding_fresh("CNY-CASH", "lx", "华泰").quantity == 100.0
    e4_after = eff_store4.get_effect(e4_id)
    assert e4_after["state"] == "applying"
    assert e4_after["compensation_task_id"] is None
    phase0_blockers, _phase0_summary = _audit_local_workflow_state(
        data_dir=data_dir4,
        effects_db_path=data_dir4 / "cash_flow_effects.sqlite3",
        compensation_log_paths=[data_dir4 / "compensation_tasks.jsonl"],
    )
    assert len(phase0_blockers) >= 1

    # Non-cash-flow versioned mutations (e.g. BUY_TARGETS_INCOMPLETE / HOLDING_TARGET_SET) remain supported
    other_biz_task = comp4.record(
        operation_type="BUY_TARGETS_INCOMPLETE",
        account="lx",
        related_record_id="trade_buy_1",
        payload={
            "targets": [{
                "type": "HOLDING_TARGET_SET",
                "identity": {"asset_id": "CNY-CASH", "account": "lx", "broker": "华泰"},
                "before": CompensationService.serialize_holding(sqlite_before),
                "target": CompensationService.serialize_holding(sqlite_target),
                "mutation": sqlite_mutation_payload,
            }],
        },
        error="other business versioned mutation",
    )
    other_biz_loaded = comp4.get_task(other_biz_task.task_id)
    assert other_biz_loaded is not None and other_biz_loaded["supported"] is True


def test_r02_legacy_bare_first_insert_provenance_isolation_and_feishu_first_insert_resume(
    tmp_path, monkeypatch
):
    """Review #4 Finding 01: Legacy bare first-insert cash-flow task (no storage_backend, no legacy_audit, empty base_record_id) is blocked on BOTH comp.retry and resolve_legacy_applying with zero writes/state changes and Phase 0 blocked, while current Feishu first-insert (storage_backend='feishu'), legacy_audit first-insert, existing Feishu row updates, and non-cash-flow first-insert tasks continue to work."""
    from src.domain.holding_mutations import HOLDING_REQUIRED_VALUE_FIELDS, HoldingTarget
    from src.maintenance.sqlite_migration import _audit_local_workflow_state

    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: "2026-07-01" if key == "cash_flow.effects.cutover_date" else default,
    )

    def _make_flow(rid: str, account: str, amount: str) -> CashFlow:
        m = ManualCashFlowFacts.require(
            RawCashFlowRecord(
                record_id=rid,
                raw_fields={
                    "flow_date": date(2026, 7, 26),
                    "account": account,
                    "broker": "华泰",
                    "amount": Decimal(amount),
                    "currency": "CNY",
                },
                source="feishu",
            )
        )
        return CashFlow(
            record_id=rid,
            flow_date=date(2026, 7, 26),
            account=account,
            broker="华泰",
            amount=float(amount),
            currency="CNY",
            flow_type=m.expected_flow_type,
            exchange_rate=1.0,
            cny_amount=float(amount),
            dedup_key=m.expected_dedup_key,
            source="manual",
        )

    class _FailOnceAccountStorage(_FakeLegacyFeishuStorage):
        def __init__(self, *, fail_account: str, holdings: list[Holding], flows: list[CashFlow]):
            super().__init__(holdings=holdings, flows=flows)
            self._fail_account = fail_account
            self._armed = False

        def arm_fail_once(self) -> None:
            self._armed = True

        def replace_holding(self, mutation_target):
            h = mutation_target.to_holding()
            if self._armed and h.account == self._fail_account:
                self._armed = False
                raise RuntimeError(f"simulated write failure on {self._fail_account}")
            return super().replace_holding(mutation_target)

    # --- Case 1: Legacy bare first-insert (sy/华泰/CNY-CASH 20, NO existing cash row,
    # NO storage_backend, NO legacy_audit, base_record_id=None, no base_row_version) ---
    dir_bare = tmp_path / "r04_bare_first_insert"
    dir_bare.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: dir_bare)
    eff_db_bare = dir_bare / "cash_flow_effects.sqlite3"
    eff_store_bare = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=eff_db_bare,
    )
    comp_log_bare = dir_bare / "compensation_tasks.jsonl"

    flow_bare = _make_flow("cf_bare_first_sy", "sy", "20.00")
    storage_bare = _FailOnceAccountStorage(
        fail_account="sy",
        holdings=[],  # sy/华泰 has NO CNY-CASH row
        flows=[flow_bare],
    )
    comp_bare = CompensationService(storage=storage_bare, queue_file=comp_log_bare)
    svc_bare = CashFlowEffectService(
        storage=storage_bare,
        store=eff_store_bare,
        calendar=_OfflineCalendar(),
        compensation=comp_bare,
    )
    svc_bare.initialize_fingerprints()
    svc_bare.scan()
    e_bare = eff_store_bare.get_latest_for_record("cf_bare_first_sy")["effect_id"]
    p_bare = svc_bare.preview(e_bare, external_action="apply_delta")

    storage_bare.arm_fail_once()
    orig_record_bare = comp_bare.record
    orig_update_bare = eff_store_bare.update_effect

    def _record_old_bare_first_insert(*, operation_type, account, related_record_id, payload, error):
        # Baseline pre-fix format: only {"targets": [...]}, zero backend provenance
        return orig_record_bare(
            operation_type=operation_type,
            account=account,
            related_record_id=related_record_id,
            payload={"targets": payload["targets"]},
            error=error,
        )

    def _crash_before_link_bare(effect_id, **kwargs):
        if kwargs.get("event_type") == "compensation_created":
            raise RuntimeError("simulated crash before compensation_created link")
        return orig_update_bare(effect_id, **kwargs)

    monkeypatch.setattr(comp_bare, "record", _record_old_bare_first_insert)
    monkeypatch.setattr(eff_store_bare, "update_effect", _crash_before_link_bare)
    with pytest.raises(RuntimeError, match="simulated crash before compensation_created link"):
        svc_bare.confirm(e_bare, preview_hash=p_bare["preview_hash"], external_action="apply_delta", confirm=True)
    monkeypatch.setattr(comp_bare, "record", orig_record_bare)
    monkeypatch.setattr(eff_store_bare, "update_effect", orig_update_bare)

    tasks_bare = [t for t in comp_bare.list_tasks(include_resolved=True) if t.get("related_record_id") == e_bare]
    assert len(tasks_bare) == 1
    t_bare = tasks_bare[0]
    t_bare_id = t_bare["task_id"]
    assert set(t_bare["payload"].keys()) == {"targets"}
    assert t_bare["payload"]["targets"][0]["before"] is None
    assert t_bare["payload"]["targets"][0]["mutation"]["base_record_id"] is None
    assert "base_row_version" not in t_bare["payload"]["targets"][0]["mutation"]
    assert t_bare["supported"] is False
    assert t_bare["status"] == "PENDING"

    jsonl_bytes_before = comp_log_bare.read_bytes()
    effect_before = eff_store_bare.get_effect(e_bare)
    events_before = eff_store_bare.list_events(e_bare)
    storage_bare.write_calls.clear()

    # Entry A: Direct CompensationService.retry (twice) -> refused, zero writes, zero log/state drift
    for _ in range(2):
        retry_res = comp_bare.retry(t_bare_id, confirm=True)
        assert retry_res["success"] is False
        assert retry_res["supported"] is False
        assert retry_res["status"] == "PENDING"
    assert storage_bare.write_calls == []
    assert storage_bare.get_holding_fresh("CNY-CASH", "sy", "华泰") is None
    assert comp_log_bare.read_bytes() == jsonl_bytes_before
    assert eff_store_bare.get_effect(e_bare) == effect_before
    assert eff_store_bare.list_events(e_bare) == events_before

    # Entry B: Feishu resolve_legacy_applying (dry_run and live confirm) -> refused, zero writes, zero drift
    for dry_flag, conf_flag in ((True, False), (False, True)):
        with pytest.raises(CashFlowEffectConflictError) as err_bare:
            svc_bare.resolve_legacy_applying(
                e_bare,
                decision="mark_compensation_pending",
                reason="attempt auto-resume unproven first insert",
                dry_run=dry_flag,
                confirm=conf_flag,
            )
        assert err_bare.value.code == "LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY"
    assert storage_bare.write_calls == []
    assert storage_bare.get_holding_fresh("CNY-CASH", "sy", "华泰") is None
    assert comp_log_bare.read_bytes() == jsonl_bytes_before
    e_bare_after = eff_store_bare.get_effect(e_bare)
    assert e_bare_after == effect_before
    assert e_bare_after["state"] == "applying"
    assert e_bare_after["compensation_task_id"] is None
    assert eff_store_bare.list_events(e_bare) == events_before

    # Phase 0 local workflow audit MUST remain blocked
    phase0_bare, _ = _audit_local_workflow_state(
        data_dir=dir_bare,
        effects_db_path=eff_db_bare,
        compensation_log_paths=[comp_log_bare],
    )
    assert any(b["code"] == "UNRESOLVED_APPLYING_OR_COMPENSATION_EFFECT" for b in phase0_bare)

    # Mixed multi-target legacy bare task (one existing row update + one first-insert, NO storage_backend/legacy_audit)
    # MUST also be refused (any first-insert target without provenance blocks auto execution)
    lx_before = _cash_h("lx", 120.0)
    lx_target = _cash_h("lx", 100.0)
    lx_mut = HoldingTarget.from_holdings(base=lx_before, target=lx_target, owned_fields={"quantity"})
    sy_new_target = Holding(
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        account="sy",
        broker="华泰",
        quantity=20.0,
        currency="CNY",
        asset_class=AssetClass.CASH,
        industry="现金",
    )
    sy_new_mut = HoldingTarget.from_holdings(
        base=None,
        target=sy_new_target,
        owned_fields=set(HOLDING_REQUIRED_VALUE_FIELDS) | {"asset_class", "industry"},
    )
    t_mixed_bare = comp_bare.record(
        operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
        account="sy",
        related_record_id="eff_mixed_bare_unproven",
        payload={
            "targets": [
                {
                    "type": "CASH_TARGET_SET",
                    "identity": {"asset_id": "CNY-CASH", "account": "lx", "broker": "华泰"},
                    "before": CompensationService.serialize_holding(lx_before),
                    "target": CompensationService.serialize_holding(lx_target),
                    "mutation": lx_mut.to_payload(),
                },
                {
                    "type": "CASH_TARGET_SET",
                    "identity": {"asset_id": "CNY-CASH", "account": "sy", "broker": "华泰"},
                    "before": None,
                    "target": CompensationService.serialize_holding(sy_new_target),
                    "mutation": sy_new_mut.to_payload(),
                },
            ],
        },
        error="legacy mixed bare task with first insert",
    )
    mixed_loaded = comp_bare.get_task(t_mixed_bare.task_id)
    assert mixed_loaded is not None and mixed_loaded["supported"] is False
    assert comp_bare.retry(t_mixed_bare.task_id, confirm=True)["supported"] is False

    # --- Case 2: Current Feishu first-insert confirm failure (carries storage_backend='feishu') ---
    # 2a: Resume via resolve_legacy_applying -> mark_compensation_pending -> svc.retry -> applied
    dir_cur1 = tmp_path / "r04_feishu_first_insert_link_retry"
    dir_cur1.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: dir_cur1)
    eff_db_cur1 = dir_cur1 / "cash_flow_effects.sqlite3"
    eff_store_cur1 = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=eff_db_cur1,
    )
    comp_log_cur1 = dir_cur1 / "compensation_tasks.jsonl"
    flow_cur1 = _make_flow("cf_cur_first_sy_1", "sy", "20.00")
    storage_cur1 = _FailOnceAccountStorage(
        fail_account="sy",
        holdings=[],
        flows=[flow_cur1],
    )
    comp_cur1 = CompensationService(storage=storage_cur1, queue_file=comp_log_cur1)
    svc_cur1 = CashFlowEffectService(
        storage=storage_cur1,
        store=eff_store_cur1,
        calendar=_OfflineCalendar(),
        compensation=comp_cur1,
    )
    svc_cur1.initialize_fingerprints()
    svc_cur1.scan()
    e_cur1 = eff_store_cur1.get_latest_for_record("cf_cur_first_sy_1")["effect_id"]
    p_cur1 = svc_cur1.preview(e_cur1, external_action="apply_delta")

    storage_cur1.arm_fail_once()
    orig_update_cur1 = eff_store_cur1.update_effect

    def _crash_cur1(effect_id, **kwargs):
        if kwargs.get("event_type") == "compensation_created":
            raise RuntimeError("simulated crash cur1")
        return orig_update_cur1(effect_id, **kwargs)

    monkeypatch.setattr(eff_store_cur1, "update_effect", _crash_cur1)
    with pytest.raises(RuntimeError, match="simulated crash cur1"):
        svc_cur1.confirm(e_cur1, preview_hash=p_cur1["preview_hash"], external_action="apply_delta", confirm=True)
    monkeypatch.setattr(eff_store_cur1, "update_effect", orig_update_cur1)

    t_cur1_list = [t for t in comp_cur1.list_tasks(include_resolved=True) if t.get("related_record_id") == e_cur1]
    assert len(t_cur1_list) == 1
    assert t_cur1_list[0]["payload"]["storage_backend"] == "feishu"
    assert t_cur1_list[0]["payload"]["handoff_source"] == "confirm_apply_failed"
    assert t_cur1_list[0]["supported"] is True
    t_cur1_id = t_cur1_list[0]["task_id"]

    dry_cur1 = svc_cur1.resolve_legacy_applying(
        e_cur1,
        decision="mark_compensation_pending",
        reason="resume feishu first insert task",
        dry_run=True,
    )
    assert dry_cur1["handoff_resume"] is True
    assert dry_cur1["existing_task_id"] == t_cur1_id
    assert dry_cur1["allowed_decisions"] == ["mark_compensation_pending"]

    storage_cur1.write_calls.clear()
    linked_cur1 = svc_cur1.resolve_legacy_applying(
        e_cur1,
        decision="mark_compensation_pending",
        reason="resume feishu first insert task",
        observed_snapshot_digest=dry_cur1["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    assert linked_cur1["handoff_resumed"] is True
    assert linked_cur1["task_id"] == t_cur1_id
    assert linked_cur1["effect"]["state"] == "compensation_pending"
    assert storage_cur1.write_calls == []

    retried_cur1 = svc_cur1.retry(e_cur1, confirm=True)
    assert retried_cur1["success"] is True
    assert retried_cur1["effect"]["state"] == "applied"
    assert storage_cur1.write_calls == [("sy", "华泰", "CNY-CASH", 20.0)]
    assert storage_cur1.get_holding_fresh("CNY-CASH", "sy", "华泰").quantity == 20.0
    phase0_cur1, _ = _audit_local_workflow_state(
        data_dir=dir_cur1,
        effects_db_path=eff_db_cur1,
        compensation_log_paths=[comp_log_cur1],
    )
    assert phase0_cur1 == []

    # 2b: Direct comp.retry FIRST on current Feishu first-insert task -> mark_applied finalizes cleanly
    dir_cur2 = tmp_path / "r04_feishu_first_insert_direct_retry"
    dir_cur2.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: dir_cur2)
    eff_db_cur2 = dir_cur2 / "cash_flow_effects.sqlite3"
    eff_store_cur2 = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=eff_db_cur2,
    )
    comp_log_cur2 = dir_cur2 / "compensation_tasks.jsonl"
    flow_cur2 = _make_flow("cf_cur_first_sy_2", "sy", "20.00")
    storage_cur2 = _FailOnceAccountStorage(
        fail_account="sy",
        holdings=[],
        flows=[flow_cur2],
    )
    comp_cur2 = CompensationService(storage=storage_cur2, queue_file=comp_log_cur2)
    svc_cur2 = CashFlowEffectService(
        storage=storage_cur2,
        store=eff_store_cur2,
        calendar=_OfflineCalendar(),
        compensation=comp_cur2,
    )
    svc_cur2.initialize_fingerprints()
    svc_cur2.scan()
    e_cur2 = eff_store_cur2.get_latest_for_record("cf_cur_first_sy_2")["effect_id"]
    p_cur2 = svc_cur2.preview(e_cur2, external_action="apply_delta")

    storage_cur2.arm_fail_once()
    orig_update_cur2 = eff_store_cur2.update_effect

    def _crash_cur2(effect_id, **kwargs):
        if kwargs.get("event_type") == "compensation_created":
            raise RuntimeError("simulated crash cur2")
        return orig_update_cur2(effect_id, **kwargs)

    monkeypatch.setattr(eff_store_cur2, "update_effect", _crash_cur2)
    with pytest.raises(RuntimeError, match="simulated crash cur2"):
        svc_cur2.confirm(e_cur2, preview_hash=p_cur2["preview_hash"], external_action="apply_delta", confirm=True)
    monkeypatch.setattr(eff_store_cur2, "update_effect", orig_update_cur2)

    t_cur2_id = [
        t for t in comp_cur2.list_tasks(include_resolved=True) if t.get("related_record_id") == e_cur2
    ][0]["task_id"]
    storage_cur2.write_calls.clear()
    direct_res = comp_cur2.retry(t_cur2_id, confirm=True)
    assert direct_res["success"] is True
    assert storage_cur2.write_calls == [("sy", "华泰", "CNY-CASH", 20.0)]

    dry_cur2 = svc_cur2.resolve_legacy_applying(
        e_cur2,
        decision="mark_applied",
        reason="finalize after feishu first insert comp retry",
        dry_run=True,
    )
    assert dry_cur2["handoff_resume"] is True
    assert dry_cur2["existing_task_status"] == "RESOLVED"
    assert dry_cur2["allowed_decisions"] == ["mark_applied", "mark_compensation_pending"]
    fin_cur2 = svc_cur2.resolve_legacy_applying(
        e_cur2,
        decision="mark_applied",
        reason="finalize after feishu first insert comp retry",
        observed_snapshot_digest=dry_cur2["observed_snapshot_digest"],
        dry_run=False,
        confirm=True,
    )
    assert fin_cur2["applied"] is True
    assert fin_cur2["effect"]["state"] == "applied"
    assert fin_cur2["effect"]["compensation_task_id"] == t_cur2_id
    phase0_cur2, _ = _audit_local_workflow_state(
        data_dir=dir_cur2,
        effects_db_path=eff_db_cur2,
        compensation_log_paths=[comp_log_cur2],
    )
    assert phase0_cur2 == []

    # --- Case 3: Existing Feishu update bare task (with base_record_id), legacy_audit first-insert task,
    # and non-cash-flow BUY_TARGETS_INCOMPLETE first-insert task remain 100% supported ---
    dir_ok = tmp_path / "r04_preserved_paths"
    dir_ok.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "get_data_dir", lambda: dir_ok)
    eff_store_ok = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=dir_ok / "cash_flow_effects.sqlite3",
    )
    storage_ok = _FakeLegacyFeishuStorage(
        holdings=[_cash_h("sy", 50.0)],
        flows=[_make_flow("cf_ok_update", "sy", "20.00")],
    )
    comp_ok = CompensationService(storage=storage_ok, queue_file=dir_ok / "compensation_tasks.jsonl")
    svc_ok = CashFlowEffectService(
        storage=storage_ok,
        store=eff_store_ok,
        calendar=_OfflineCalendar(),
        compensation=comp_ok,
    )
    sy_existing = _cash_h("sy", 50.0)
    sy_updated = _cash_h("sy", 70.0)
    sy_upd_mut = HoldingTarget.from_holdings(base=sy_existing, target=sy_updated, owned_fields={"quantity"})
    t_upd_bare = comp_ok.record(
        operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
        account="sy",
        related_record_id="eff_ok_upd_bare",
        payload={
            "targets": [{
                "type": "CASH_TARGET_SET",
                "identity": {"asset_id": "CNY-CASH", "account": "sy", "broker": "华泰"},
                "before": CompensationService.serialize_holding(sy_existing),
                "target": CompensationService.serialize_holding(sy_updated),
                "mutation": sy_upd_mut.to_payload(),
            }],
        },
        error="legacy feishu existing-row update",
    )
    assert comp_ok.get_task(t_upd_bare.task_id)["supported"] is True
    assert comp_ok.retry(t_upd_bare.task_id, confirm=True)["success"] is True
    assert storage_ok.get_holding_fresh("CNY-CASH", "sy", "华泰").quantity == 70.0

    # Legacy resolve_legacy_applying first-insert task carrying legacy_audit (even without storage_backend)
    storage_audit = _FakeLegacyFeishuStorage(holdings=[], flows=[_make_flow("cf_audit_first", "sy", "20.00")])
    comp_audit = CompensationService(storage=storage_audit, queue_file=dir_ok / "comp_audit.jsonl")
    t_audit_first = comp_audit.record(
        operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
        account="sy",
        related_record_id="eff_audit_first",
        payload={
            "handoff_source": "resolve_legacy_applying",
            "legacy_audit": {
                "decision": "mark_compensation_pending",
                "observed_snapshot_digest": "digest-feishu-audit",
                "observed_targets": [{"account": "sy", "broker": "华泰", "asset_id": "CNY-CASH"}],
            },
            "targets": [{
                "type": "CASH_TARGET_SET",
                "identity": {"asset_id": "CNY-CASH", "account": "sy", "broker": "华泰"},
                "before": None,
                "target": CompensationService.serialize_holding(sy_new_target),
                "mutation": sy_new_mut.to_payload(),
            }],
        },
        error="legacy audit first insert",
    )
    assert comp_audit.get_task(t_audit_first.task_id)["supported"] is True
    assert comp_audit.retry(t_audit_first.task_id, confirm=True)["success"] is True
    assert storage_audit.get_holding_fresh("CNY-CASH", "sy", "华泰").quantity == 20.0

    # Non-cash-flow BUY_TARGETS_INCOMPLETE first-insert HOLDING_TARGET_SET remains supported
    t_buy_first = comp_ok.record(
        operation_type="BUY_TARGETS_INCOMPLETE",
        account="sy",
        related_record_id="trade_buy_first_1",
        payload={
            "targets": [{
                "type": "HOLDING_TARGET_SET",
                "identity": {"asset_id": "CNY-CASH", "account": "sy", "broker": "华泰"},
                "before": None,
                "target": CompensationService.serialize_holding(sy_new_target),
                "mutation": sy_new_mut.to_payload(),
            }],
        },
        error="buy first insert",
    )
    assert comp_ok.get_task(t_buy_first.task_id)["supported"] is True
    assert svc_ok is not None
