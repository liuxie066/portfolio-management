"""Offline unit & integration tests for ManualHoldingService and NFKC broker policy."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import pytest

from src.app.cash_flow_effect_store import CashFlowEffectStore, compute_effect_source_hash
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.manual_holding_service import ManualHoldingError, ManualHoldingService
from src.domain.broker_policy import BrokerPolicyError
from src.models import AssetType
from src.storage.sqlite import SqliteStorage
from src.storage.sqlite.connection import NumericDomainError


def _setup_manual(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    storage = SqliteStorage(
        db_path=data_dir / "portfolio.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )
    evidence = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    effect_store = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir / "cash_flow_effects.sqlite3",
    )
    storage.accounts.create_account(account_id="lx", display_name="LX")
    svc = ManualHoldingService(
        storage=storage,
        evidence_store=evidence,
        effect_store=effect_store,
    )
    return storage, evidence, effect_store, svc


def test_manual_holding_dry_run_and_confirm_gate_zero_writes(tmp_path):
    storage, _ev, _eff, svc = _setup_manual(tmp_path)
    seq_before = storage.get_write_seq()

    # Default dry_run=True -> zero writes
    preview = svc.create_holding(
        account_id="lx",
        broker="盈透",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity=Decimal("12.123456789012"),
        avg_cost=Decimal("185.12345678"),
        currency="USD",
        snapshot_as_of="2026-07-26",
    )
    assert preview["dry_run"] is True
    assert preview["applied"] is False
    assert preview["holding"]["quantity"] == "12.123456789012"
    assert preview["holding"]["avg_cost"] == "185.12345678"
    assert storage.get_write_seq() == seq_before
    assert storage.holdings.list_holding_decimal_rows(account="lx") == []

    # dry_run=True, confirm=True -> STILL zero writes!
    preview_confirmed_dry = svc.create_holding(
        account_id="lx",
        broker="盈透",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity="12.123456789012",
        currency="USD",
        dry_run=True,
        confirm=True,
    )
    assert preview_confirmed_dry["applied"] is False
    assert storage.get_write_seq() == seq_before

    # dry_run=False, confirm=False -> rejected, zero writes
    with pytest.raises(ManualHoldingError) as exc:
        svc.create_holding(
            account_id="lx",
            broker="盈透",
            asset_id="AAPL",
            asset_name="Apple",
            asset_type=AssetType.US_STOCK,
            quantity="12.123456789012",
            currency="USD",
            dry_run=False,
            confirm=False,
        )
    assert exc.value.code == "CONFIRMATION_REQUIRED"
    assert storage.get_write_seq() == seq_before

    # Real create preserves exact 12-decimal quantity & 8-decimal avg_cost (no float!)
    created = svc.create_holding(
        account_id="lx",
        broker="盈透",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity=Decimal("12.123456789012"),
        avg_cost=Decimal("185.12345678"),
        currency="USD",
        snapshot_as_of="2026-07-26",
        dry_run=False,
        confirm=True,
    )
    assert created["applied"] is True
    assert created["holding"]["quantity"] == "12.123456789012"
    assert created["holding"]["avg_cost"] == "185.12345678"
    assert created["holding"]["row_version"] == 1
    assert created["holding"]["manual_snapshot_at_utc"] is not None
    assert storage.accounts.get_account("lx")["manual_snapshot_at_utc"] is not None
    assert len(storage.accounts.list_audit_logs(entity_type="holding", record_id=created["holding"]["record_id"])) == 1

    # Numeric precision violations rejected
    with pytest.raises(NumericDomainError) as num_err:
        svc.create_holding(
            account_id="lx",
            broker="盈透",
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            quantity="100.005",
            currency="CNY",
        )
    assert num_err.value.code == "CASH_PRECISION_EXCEEDED"


def test_manual_holding_broker_policy_nfkc_futu_aliases_and_collisions(tmp_path):
    storage, evidence, _eff, svc = _setup_manual(tmp_path)

    # Unmanaged account rejects Futu & all NFKC/full-width aliases with AMBIGUOUS_FUTU_BROKER_ALIAS
    for alias in ("富途", "Futu", "Ｆｕｔｕ", "Moomoo", "ＭＯＯＭＯＯ", "富 途", "富\u3000途"):
        with pytest.raises(BrokerPolicyError) as exc:
            svc.create_holding(
                account_id="lx",
                broker=alias,
                asset_id="00700",
                asset_name="Tencent",
                asset_type=AssetType.HK_STOCK,
                quantity="100",
                currency="HKD",
            )
        assert exc.value.code == "AMBIGUOUS_FUTU_BROKER_ALIAS"
        assert exc.value.status_code == 409

    # Managed Futu account rejects Futu & all aliases with FUTU_MANAGED_HOLDING_READONLY
    evidence.save_cash_write("lx", {"status": "verified", "snapshot_id": "s1"})
    for alias in ("富途", "Futu", "Ｆｕｔｕ", "ＭＯＯＭＯＯ", "富 途"):
        with pytest.raises(BrokerPolicyError) as exc:
            svc.create_holding(
                account_id="lx",
                broker=alias,
                asset_id="00700",
                asset_name="Tencent",
                asset_type=AssetType.HK_STOCK,
                quantity="100",
                currency="HKD",
            )
        assert exc.value.code == "FUTU_MANAGED_HOLDING_READONLY"
        assert exc.value.status_code == 409

    # Unknown broker rejected 422
    for bad in ("", "未知", "N/A", "manual", "手动"):
        with pytest.raises(BrokerPolicyError) as exc:
            svc.create_holding(
                account_id="lx",
                broker=bad,
                asset_id="00700",
                asset_name="Tencent",
                asset_type=AssetType.HK_STOCK,
                quantity="100",
                currency="HKD",
            )
        assert exc.value.code == "INVALID_BROKER_IDENTITY"
        assert exc.value.status_code == 422

    # Same-account width/case/whitespace collision rejected 409 AMBIGUOUS_BROKER_NAME
    svc.create_holding(
        account_id="lx",
        broker="IBKR",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity="10",
        currency="USD",
        dry_run=False,
        confirm=True,
    )
    for variant in ("ibkr", "ＩＢＫＲ", "I B K R"):
        with pytest.raises(BrokerPolicyError) as exc:
            svc.create_holding(
                account_id="lx",
                broker=variant,
                asset_id="MSFT",
                asset_name="Microsoft",
                asset_type=AssetType.US_STOCK,
                quantity="5",
                currency="USD",
            )
        assert exc.value.code == "AMBIGUOUS_BROKER_NAME"
        assert exc.value.status_code == 409

    # Existing futu_sync row is read-only on PATCH and marked editable_by_manual=False
    futu_row = storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="00700",
        asset_name="Tencent",
        asset_type=AssetType.HK_STOCK,
        quantity="200",
        currency="HKD",
        data_source="futu_sync",
    )
    listed = svc.list_account_holdings("lx")["holdings"]
    by_rid = {h["record_id"]: h for h in listed}
    assert by_rid[futu_row["record_id"]]["editable_by_manual"] is False
    assert by_rid[futu_row["record_id"]]["readonly_reason"] == "FUTU_MANAGED_HOLDING_READONLY"

    with pytest.raises(BrokerPolicyError) as patch_err:
        svc.update_holding(
            futu_row["record_id"],
            expected_row_version=1,
            quantity="300",
            dry_run=False,
            confirm=True,
        )
    assert patch_err.value.code == "FUTU_MANAGED_HOLDING_READONLY"


def test_manual_holding_patch_version_conflict_and_batch_snapshot_cas(tmp_path):
    storage, evidence, _eff, svc = _setup_manual(tmp_path)

    r1 = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="600519",
        asset_name="茅台",
        asset_type=AssetType.A_STOCK,
        quantity="100",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )["holding"]
    r2 = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="000001",
        asset_name="平安银行",
        asset_type=AssetType.A_STOCK,
        quantity="500",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )["holding"]

    # Update bumps row_version 1 -> 2; stale version rejected 409
    upd = svc.update_holding(
        r1["record_id"],
        expected_row_version=1,
        quantity="120",
        dry_run=False,
        confirm=True,
    )
    assert upd["after"]["row_version"] == 2
    assert upd["after"]["quantity"] == "120"

    with pytest.raises(ManualHoldingError) as ver_err:
        svc.update_holding(
            r1["record_id"],
            expected_row_version=1,
            quantity="130",
            dry_run=False,
            confirm=True,
        )
    assert ver_err.value.code == "HOLDING_VERSION_CONFLICT"
    assert ver_err.value.status_code == 409

    # Batch snapshot preview -> zero writes
    seq_before = storage.get_write_seq()
    batch_items = [
        {
            "asset_id": "600519",
            "asset_name": "茅台",
            "asset_type": "a_stock",
            "quantity": "150",
            "currency": "CNY",
        },
        {
            "asset_id": "510300",
            "asset_name": "沪深300ETF",
            "asset_type": "exchange_fund",
            "quantity": "1000.5",
            "currency": "CNY",
        },
    ]
    preview = svc.batch_snapshot(
        account_id="lx",
        broker="华泰",
        items=batch_items,
        snapshot_as_of="2026-07-26",
        zero_missing_in_broker=True,
        dry_run=True,
        confirm=True,
    )
    assert preview["applied"] is False
    assert preview["diff"]["create_count"] == 1
    assert preview["diff"]["update_count"] == 1
    assert preview["diff"]["zero_count"] == 1
    assert storage.get_write_seq() == seq_before

    # Drift detection: changing manages_cash invalidates preview_hash -> 409 SNAPSHOT_PREVIEW_STALE
    evidence.save_cash_write("lx", {"status": "verified", "snapshot_id": "s2"})
    with pytest.raises(ManualHoldingError) as stale_err:
        svc.batch_snapshot(
            account_id="lx",
            broker="华泰",
            items=batch_items,
            snapshot_as_of="2026-07-26",
            zero_missing_in_broker=True,
            dry_run=False,
            confirm=True,
            preview_hash=preview["preview_hash"],
        )
    assert stale_err.value.code == "SNAPSHOT_PREVIEW_STALE"
    assert stale_err.value.status_code == 409

    # Re-preview under new manages_cash state, then mutate r1 concurrently -> SNAPSHOT_PREVIEW_STALE
    preview2 = svc.batch_snapshot(
        account_id="lx",
        broker="华泰",
        items=batch_items,
        snapshot_as_of="2026-07-26",
        zero_missing_in_broker=True,
        dry_run=True,
    )
    svc.update_holding(r1["record_id"], expected_row_version=2, quantity="125", dry_run=False, confirm=True)
    with pytest.raises(ManualHoldingError) as stale_err2:
        svc.batch_snapshot(
            account_id="lx",
            broker="华泰",
            items=batch_items,
            snapshot_as_of="2026-07-26",
            zero_missing_in_broker=True,
            dry_run=False,
            confirm=True,
            preview_hash=preview2["preview_hash"],
        )
    assert stale_err2.value.code == "SNAPSHOT_PREVIEW_STALE"

    # Re-preview & confirm atomically
    preview3 = svc.batch_snapshot(
        account_id="lx",
        broker="华泰",
        items=batch_items,
        snapshot_as_of="2026-07-26",
        zero_missing_in_broker=True,
        dry_run=True,
    )
    applied = svc.batch_snapshot(
        account_id="lx",
        broker="华泰",
        items=batch_items,
        snapshot_as_of="2026-07-26",
        zero_missing_in_broker=True,
        dry_run=False,
        confirm=True,
        preview_hash=preview3["preview_hash"],
    )
    assert applied["applied"] is True
    assert applied["created_count"] == 1
    assert applied["updated_count"] == 1
    assert applied["zeroed_count"] == 1
    assert storage.holdings.get_holding_decimal_row(r1["record_id"])["quantity"] == Decimal("150")
    assert storage.holdings.get_holding_decimal_row(r2["record_id"])["quantity"] == Decimal("0")
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="华泰", asset_id="510300")["quantity"] == Decimal("1000.5")


def test_manual_cash_write_blocked_while_effect_is_applying(tmp_path):
    storage, _ev, effect_store, svc = _setup_manual(tmp_path)
    cash_row = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )["holding"]

    source = {
        "record_id": "cf_1",
        "account": "lx",
        "broker": "华泰",
        "currency": "CNY",
        "signed_amount": "50.00",
        "flow_date": "2026-07-26",
    }
    eff = effect_store.create_version(
        source=source,
        source_hash=compute_effect_source_hash(source),
        state="pending",
        mode="apply",
    )
    effect_store.update_effect(
        eff["effect_id"],
        state="applying",
        fields={
            "targets_json": [{
                "account": "lx",
                "broker": "华泰",
                "asset_id": "CNY-CASH",
                "currency": "CNY",
                "quantity": 150.0,
            }],
        },
        event_type="applying",
        expected_states={"pending"},
    )

    with pytest.raises(ManualHoldingError) as exc:
        svc.update_holding(
            cash_row["record_id"],
            expected_row_version=1,
            quantity="200.00",
            dry_run=False,
            confirm=True,
        )
    assert exc.value.code == "EFFECT_APPLYING_IN_PROGRESS"
    assert exc.value.status_code == 409
    assert storage.holdings.get_holding_decimal_row(cash_row["record_id"])["quantity"] == Decimal("100")


def test_finding_04_outer_wrapped_futu_aliases_rejected_on_manual_holding_writes(tmp_path):
    """Finding #04 [High]: Outer-wrapped Futu aliases blocked on both managed & unmanaged accounts."""
    _storage, ev, _effect_store, svc = _setup_manual(tmp_path)
    ev.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-f04",
            "cash_read_started_at": "2026-07-26T10:00:00+08:00",
            "observed_at_utc": "2026-07-26T02:00:05Z",
        },
    )
    for alias in ("（Ｆｕｔｕ）", "(Futu)", "【富途】", "[Moomoo]"):
        with pytest.raises(BrokerPolicyError) as err:
            svc.create_holding(
                account_id="lx",
                broker=alias,
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                asset_type=AssetType.CASH,
                quantity="100.00",
                currency="CNY",
                dry_run=False,
                confirm=True,
            )
        assert err.value.code == "FUTU_MANAGED_HOLDING_READONLY"
        assert err.value.status_code == 409

    _storage2, _ev2, _effect_store2, svc_unmanaged = _setup_manual(tmp_path / "unmanaged")
    with pytest.raises(BrokerPolicyError) as err2:
        svc_unmanaged.create_holding(
            account_id="lx",
            broker="（Ｆｕｔｕ）",
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            quantity="100.00",
            currency="CNY",
            dry_run=False,
            confirm=True,
        )
    assert err2.value.code == "AMBIGUOUS_FUTU_BROKER_ALIAS"
    assert err2.value.status_code == 409


def test_finding_05_imported_whitespace_broker_rejected_as_ambiguous(tmp_path):
    """Finding #05 [High]: Existing broker with trailing or fullwidth spaces returns AMBIGUOUS_BROKER_NAME."""
    storage, _ev, _effect_store, svc = _setup_manual(tmp_path)

    # Seed legacy imported row with trailing ASCII space 'IBKR '
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO holdings(
                record_id, account, broker, asset_id, asset_name, asset_type,
                quantity, currency, data_source, row_version,
                created_at_utc, updated_at_utc
            ) VALUES (
                'hld_ws_1', 'lx', 'IBKR ', 'CNY-CASH', '人民币现金', 'cash',
                '100', 'CNY', 'manual', 1,
                '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z'
            )
            """
        )

    # Creating 'IBKR' in same account MUST be rejected with 409 AMBIGUOUS_BROKER_NAME (no duplicate!)
    with pytest.raises(BrokerPolicyError) as ws_err:
        svc.create_holding(
            account_id="lx",
            broker="IBKR",
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            quantity="100.00",
            currency="CNY",
            dry_run=False,
            confirm=True,
        )
    assert ws_err.value.code == "AMBIGUOUS_BROKER_NAME"
    assert ws_err.value.status_code == 409

    # Fullwidth space broker '\u3000Schwab\u3000' also collides with 'Schwab'
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO holdings(
                record_id, account, broker, asset_id, asset_name, asset_type,
                quantity, currency, data_source, row_version,
                created_at_utc, updated_at_utc
            ) VALUES (
                'hld_ws_2', 'lx', '\u3000Schwab\u3000', 'AAPL', 'Apple', 'us_stock',
                '10', 'USD', 'manual', 1,
                '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z'
            )
            """
        )
    with pytest.raises(BrokerPolicyError) as fw_err:
        svc.create_holding(
            account_id="lx",
            broker="Schwab",
            asset_id="USD-CASH",
            asset_name="美元现金",
            asset_type=AssetType.CASH,
            quantity="50.00",
            currency="USD",
            dry_run=False,
            confirm=True,
        )
    assert fw_err.value.code == "AMBIGUOUS_BROKER_NAME"
    assert fw_err.value.status_code == 409

    # Exact physical broker match (no whitespace mismatch) STILL allows multi-asset holdings!
    c1 = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity="10",
        currency="USD",
        dry_run=False,
        confirm=True,
    )
    c2 = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="200.00",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )
    assert c1["applied"] is True
    assert c2["applied"] is True


def test_finding_08_compensation_pending_blocks_manual_cash_writes_and_allows_unrelated(
    tmp_path,
):
    """Finding #08 [High]: compensation_pending blocks create, PATCH, and batch zero; allows unrelated rows."""
    storage, _ev, effect_store, svc = _setup_manual(tmp_path)

    # Seed cash row (simulating independent row after Path A -> compensation_pending) + unrelated stock
    cash_row = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="40.00",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )["holding"]
    stock_row = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity="10",
        currency="USD",
        dry_run=False,
        confirm=True,
    )["holding"]

    source = {
        "record_id": "cf_comp_1",
        "account": "lx",
        "broker": "华泰",
        "currency": "CNY",
        "signed_amount": "40.00",
        "flow_date": "2026-07-26",
    }
    eff = effect_store.create_version(
        source=source,
        source_hash=compute_effect_source_hash(source),
        state="pending",
        mode="apply",
    )
    effect_store.update_effect(
        eff["effect_id"],
        state="compensation_pending",
        fields={
            "compensation_task_id": "comp_test_1",
            "targets_json": [{
                "account": "lx",
                "broker": "华泰",
                "asset_id": "CNY-CASH",
                "currency": "CNY",
                "quantity": 40.0,
            }],
        },
        event_type="recovered_compensation_required",
        expected_states={"pending"},
    )

    # 1. PATCH on disputed CNY-CASH -> blocked 409
    with pytest.raises(ManualHoldingError) as patch_err:
        svc.update_holding(
            cash_row["record_id"],
            expected_row_version=1,
            quantity="200.00",
            dry_run=False,
            confirm=True,
        )
    assert patch_err.value.code == "EFFECT_APPLYING_IN_PROGRESS"
    assert patch_err.value.details["state"] == "compensation_pending"

    # 2. Batch snapshot zeroing disputed CNY-CASH -> blocked 409
    with pytest.raises(ManualHoldingError) as batch_err:
        svc.batch_snapshot(
            account_id="lx",
            broker="华泰",
            items=[{
                "asset_id": "AAPL",
                "asset_name": "Apple",
                "asset_type": "us_stock",
                "quantity": "10",
                "currency": "USD",
            }],
            snapshot_as_of="2026-07-26",
            zero_missing_in_broker=True,
            dry_run=True,
        )
    assert batch_err.value.code == "EFFECT_APPLYING_IN_PROGRESS"

    # 3. Create disputed target CASH when absent (e.g., USD-CASH compensation_pending) -> blocked 409
    src_usd = {
        "record_id": "cf_comp_usd",
        "account": "lx",
        "broker": "华泰",
        "currency": "USD",
        "signed_amount": "50.00",
        "flow_date": "2026-07-26",
    }
    eff_usd = effect_store.create_version(
        source=src_usd,
        source_hash=compute_effect_source_hash(src_usd),
        state="pending",
        mode="apply",
    )
    effect_store.update_effect(
        eff_usd["effect_id"],
        state="compensation_pending",
        fields={
            "compensation_task_id": "comp_test_usd",
            "targets_json": [{
                "account": "lx",
                "broker": "华泰",
                "asset_id": "USD-CASH",
                "currency": "USD",
                "quantity": 50.0,
            }],
        },
        event_type="recovered_compensation_required",
        expected_states={"pending"},
    )
    with pytest.raises(ManualHoldingError) as create_err:
        svc.create_holding(
            account_id="lx",
            broker="华泰",
            asset_id="USD-CASH",
            asset_name="美元现金",
            asset_type=AssetType.CASH,
            quantity="50.00",
            currency="USD",
            dry_run=False,
            confirm=True,
        )
    assert create_err.value.code == "EFFECT_APPLYING_IN_PROGRESS"

    # 4. Unrelated rows (stock AAPL + different broker HKD-CASH) STILL succeed!
    upd_stock = svc.update_holding(
        stock_row["record_id"],
        expected_row_version=1,
        quantity="15",
        dry_run=False,
        confirm=True,
    )
    assert upd_stock["applied"] is True
    other_cash = svc.create_holding(
        account_id="lx",
        broker="招商",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="300.00",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )
    assert other_cash["applied"] is True
    assert storage.holdings.get_holding_decimal_row(cash_row["record_id"])["quantity"] == Decimal("40")


def test_r01_broker_variant_blocked_across_pending_applying_compensation_and_create_patch_batch(
    tmp_path, monkeypatch
):
    """R01 [High]: Case/width/wrapper broker variants blocked across pending/applying/compensation_pending and create/PATCH/batch."""
    from src import config
    from src.app.cash_flow_api_service import CashFlowApiService
    from src.app.cash_flow_effect_service import CashFlowEffectService

    storage, ev, effect_store, svc = _setup_manual(tmp_path)
    data_dir = storage.connection_manager.quiesce_data_dir
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: "2026-07-01" if key == "cash_flow.effects.cutover_date" else default,
    )

    class _Cal:
        def get_trading_day_status(self, d):
            return {"is_trading_day": True, "date": d.isoformat()}

    eff_svc = CashFlowEffectService(storage=storage, store=effect_store, calendar=_Cal())
    api = CashFlowApiService(
        storage=storage,
        evidence_store=ev,
        effect_store=effect_store,
        effect_service=eff_svc,
    )

    # Seed unrelated holding on 华泰 to test PATCH broker rename attempts
    ht_stock = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="600519",
        asset_name="贵州茅台",
        asset_type=AssetType.A_STOCK,
        quantity="10",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )["holding"]

    # 1. Pending first-insert IBKR cash flow (no IBKR holding row yet!)
    cf = api.create_cash_flow(
        account="lx",
        broker="IBKR",
        flow_date="2026-07-26",
        amount="40.00",
        currency="CNY",
        client_request_id="req-r01-ibkr-1",
        dry_run=False,
        confirm=True,
    )
    eff_id = cf["effect"]["effect_id"]
    assert cf["effect"]["state"] == "pending"

    variants = ("ibkr", "ＩＢＫＲ", "(IBKR)", "I B K R")
    for bad_broker in variants:
        with pytest.raises(BrokerPolicyError) as ce:
            svc.create_holding(
                account_id="lx",
                broker=bad_broker,
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                asset_type=AssetType.CASH,
                quantity="140.00",
                currency="CNY",
                dry_run=False,
                confirm=True,
            )
        assert ce.value.code == "AMBIGUOUS_BROKER_NAME"
        assert ce.value.status_code == 409

        with pytest.raises(BrokerPolicyError) as pe:
            svc.update_holding(
                ht_stock["record_id"],
                expected_row_version=1,
                broker=bad_broker,
                dry_run=False,
                confirm=True,
            )
        assert pe.value.code == "AMBIGUOUS_BROKER_NAME"

        with pytest.raises(BrokerPolicyError) as be:
            svc.batch_snapshot(
                account_id="lx",
                broker=bad_broker,
                items=[{
                    "asset_id": "CNY-CASH",
                    "asset_name": "人民币现金",
                    "asset_type": "cash",
                    "quantity": "140.00",
                    "currency": "CNY",
                }],
                snapshot_as_of="2026-07-26",
                dry_run=True,
            )
        assert be.value.code == "AMBIGUOUS_BROKER_NAME"

    # Multi-asset holding on EXACT IBKR (non-CASH) & unrelated broker 招商 STILL succeed!
    exact_stock = svc.create_holding(
        account_id="lx",
        broker="IBKR",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity="5",
        currency="USD",
        dry_run=False,
        confirm=True,
    )
    assert exact_stock["applied"] is True
    unrelated_cash = svc.create_holding(
        account_id="lx",
        broker="招商",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="200.00",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )
    assert unrelated_cash["applied"] is True

    # 2. Transition effect to applying (first-insert, still no IBKR CNY-CASH row)
    prev = api.preview_effect(eff_id, external_action="apply_delta")
    effect_store.update_effect(
        eff_id,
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
        expected_states={"previewed"},
        expected_preview_hash=prev["preview_hash"],
    )
    for bad_broker in variants:
        with pytest.raises((BrokerPolicyError, ManualHoldingError)) as ae:
            svc.create_holding(
                account_id="lx",
                broker=bad_broker,
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                asset_type=AssetType.CASH,
                quantity="40.00",
                currency="CNY",
                dry_run=False,
                confirm=True,
            )
        assert ae.value.status_code == 409
    # Direct normalized _assert_no_applying_cash_effect guard also catches variants!
    for bad_broker in variants:
        with pytest.raises(ManualHoldingError) as ne:
            svc._assert_no_applying_cash_effect([("lx", bad_broker, "CNY-CASH")])
        assert ne.value.code == "EFFECT_APPLYING_IN_PROGRESS"

    # 3. Transition effect to compensation_pending -> variants STILL blocked!
    effect_store.update_effect(
        eff_id,
        state="compensation_pending",
        fields={"compensation_task_id": "repair_r01_1"},
        event_type="recovered_compensation_required",
        expected_states={"applying"},
        allow_applying_transition=True,
    )
    for bad_broker in variants:
        with pytest.raises(ManualHoldingError) as cpe:
            svc._assert_no_applying_cash_effect([("lx", bad_broker, "CNY-CASH")])
        assert cpe.value.code == "EFFECT_APPLYING_IN_PROGRESS"
        with pytest.raises((BrokerPolicyError, ManualHoldingError)) as cpe2:
            svc.create_holding(
                account_id="lx",
                broker=bad_broker,
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                asset_type=AssetType.CASH,
                quantity="40.00",
                currency="CNY",
                dry_run=False,
                confirm=True,
            )
        assert cpe2.value.status_code == 409

    # Zero ibkr rows exist in DB
    all_rows = storage.holdings.list_holding_decimal_rows(account="lx")
    assert all(r["broker"] not in variants for r in all_rows)


def test_r03_cash_and_non_option_reject_non_one_multiplier_and_preserve_options_and_legacy_rows(
    tmp_path,
):
    """R03 [High]: Cash/non-options reject non-1 contract_multiplier; options preserved; legacy anomalous rows never amplified."""
    from src.app.account_group_service import AccountGroupService
    from src.domain.group_aggregation import ValuationRow, aggregate_group_holdings

    storage, _ev, _eff, svc = _setup_manual(tmp_path)

    # 1. Create cash with contract_multiplier=100 -> rejected 422 on both dry_run & confirm
    for dry_flag, conf_flag in ((True, False), (False, True)):
        with pytest.raises(ManualHoldingError) as err:
            svc.create_holding(
                account_id="lx",
                broker="华泰",
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                asset_type=AssetType.CASH,
                quantity="100.00",
                currency="CNY",
                contract_multiplier=100,
                dry_run=dry_flag,
                confirm=conf_flag,
            )
        assert err.value.code == "INVALID_HOLDING_PAYLOAD"
        assert err.value.status_code == 422

    # Non-option stock with contract_multiplier=100 -> rejected 422
    with pytest.raises(ManualHoldingError) as stock_err:
        svc.create_holding(
            account_id="lx",
            broker="华泰",
            asset_id="600519",
            asset_name="贵州茅台",
            asset_type=AssetType.A_STOCK,
            quantity="10",
            currency="CNY",
            contract_multiplier=100,
            dry_run=False,
            confirm=True,
        )
    assert stock_err.value.code == "INVALID_HOLDING_PAYLOAD"

    # Cash with contract_multiplier=1 -> accepted & normalized to None
    cash_ok = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
        contract_multiplier=1,
        dry_run=False,
        confirm=True,
    )
    assert cash_ok["applied"] is True
    assert cash_ok["holding"]["contract_multiplier"] is None

    # Legitimate option with contract_multiplier=100 -> accepted!
    opt_ok = svc.create_holding(
        account_id="lx",
        broker="IBKR",
        asset_id="AAPL260918C200",
        asset_name="AAPL Call",
        asset_type=AssetType.OPTION,
        quantity="2",
        currency="USD",
        contract_multiplier=100,
        dry_run=False,
        confirm=True,
    )
    assert opt_ok["applied"] is True
    assert opt_ok["holding"]["contract_multiplier"] == 100

    # 2. PATCH option -> us_stock WITHOUT clearing contract_multiplier=100 -> rejected 422!
    with pytest.raises(ManualHoldingError) as patch_err:
        svc.update_holding(
            opt_ok["holding"]["record_id"],
            expected_row_version=1,
            asset_type=AssetType.US_STOCK,
            dry_run=False,
            confirm=True,
        )
    assert patch_err.value.code == "INVALID_HOLDING_PAYLOAD"
    assert patch_err.value.status_code == 422

    # PATCH option -> us_stock WITH clearing contract_multiplier=None -> accepted!
    patch_ok = svc.update_holding(
        opt_ok["holding"]["record_id"],
        expected_row_version=1,
        asset_type=AssetType.US_STOCK,
        contract_multiplier=None,
        dry_run=False,
        confirm=True,
    )
    assert patch_ok["applied"] is True
    assert patch_ok["after"]["contract_multiplier"] is None

    # Re-create an option for valuation check
    svc.create_holding(
        account_id="lx",
        broker="IBKR",
        asset_id="MSFT260918C400",
        asset_name="MSFT Call",
        asset_type=AssetType.OPTION,
        quantity="1",
        currency="CNY",
        contract_multiplier=100,
        dry_run=False,
        confirm=True,
    )

    # 3. Batch snapshot with cash contract_multiplier=100 -> rejected 422!
    with pytest.raises(ManualHoldingError) as batch_err:
        svc.batch_snapshot(
            account_id="lx",
            broker="华泰",
            items=[{
                "asset_id": "CNY-CASH",
                "asset_name": "人民币现金",
                "asset_type": "cash",
                "quantity": "100.00",
                "currency": "CNY",
                "contract_multiplier": 100,
            }],
            snapshot_as_of="2026-07-26",
            dry_run=True,
        )
    assert batch_err.value.code == "INVALID_HOLDING_PAYLOAD"

    # 4. Pre-existing legacy anomalous CASH row (contract_multiplier=100 in DB) MUST NOT be amplified!
    storage.accounts.create_account(account_id="legacy_acc", display_name="Legacy", sync_mode="manual")
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO holdings(
                record_id, account, broker, asset_id, asset_name, asset_type,
                quantity, avg_cost, contract_multiplier, currency,
                asset_class, industry, tag_json, data_source,
                row_version, legacy_created_at, legacy_updated_at,
                created_at_utc, updated_at_utc
            ) VALUES (
                'hld_legacy_cash_mult', 'legacy_acc', '中信', 'CNY-CASH', '人民币现金', 'cash',
                '100', NULL, 100, 'CNY', '现金', '现金', '[]', 'feishu_import',
                1, '2026-07-26', '2026-07-26', '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z'
            )
            """
        )
    ag = AccountGroupService(storage=storage, futu_profiles={})
    overview = ag.get_adhoc_group_overview(["legacy_acc"])
    assert overview["valuation_completeness"]["status"] == "complete"
    assert overview["total_value_cny"] == "100.00"  # NOT 10000.00!

    # Direct domain aggregation also never amplifies legacy cash row, while keeping option 100x!
    direct_agg = aggregate_group_holdings([
        ValuationRow(
            account="legacy_acc",
            broker="中信",
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type="cash",
            currency="CNY",
            quantity=Decimal("100"),
            cny_price=Decimal("1"),
            contract_multiplier=100,
        ),
        ValuationRow(
            account="lx",
            broker="IBKR",
            asset_id="MSFT260918C400",
            asset_name="MSFT Call",
            asset_type="option",
            currency="CNY",
            quantity=Decimal("1"),
            cny_price=Decimal("5"),
            contract_multiplier=100,
        ),
    ])
    # 100 * 1 (NOT 10000) + 1 * 5 * 100 (500) = 600.00
    assert direct_agg["total_value_cny"] == "600.00"


def test_r04_cash_identity_currency_mismatch_rejected_before_write_and_unblocked_scan(
    tmp_path, monkeypatch
):
    """R04 [High]: Mismatched CASH currency, non-cash on reserved ID, and unknown cash ID rejected; valid scans stay unblocked."""
    from src import config
    from src.app.cash_flow_api_service import CashFlowApiService
    from src.app.cash_flow_effect_service import CashFlowEffectService

    storage, ev, effect_store, svc = _setup_manual(tmp_path)
    data_dir = storage.connection_manager.quiesce_data_dir
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: "2026-07-01" if key == "cash_flow.effects.cutover_date" else default,
    )

    seq_before = storage.get_write_seq()

    bad_creates = [
        # Wrong currency for CNY-CASH
        dict(asset_id="CNY-CASH", asset_name="Bad Cash", asset_type=AssetType.CASH, currency="USD"),
        # Wrong currency for USD-CASH
        dict(asset_id="USD-CASH", asset_name="Bad Cash", asset_type=AssetType.CASH, currency="CNY"),
        # Lowercase reserved cash asset_id
        dict(asset_id="cny-cash", asset_name="Lower Cash", asset_type=AssetType.CASH, currency="CNY"),
        # Unsupported cash asset_id
        dict(asset_id="EUR-CASH", asset_name="Euro Cash", asset_type=AssetType.CASH, currency="EUR"),
        # Non-cash using reserved cash asset_id
        dict(asset_id="CNY-CASH", asset_name="Stock Fake", asset_type=AssetType.A_STOCK, currency="CNY"),
        dict(asset_id="cny-cash", asset_name="Stock Fake", asset_type=AssetType.A_STOCK, currency="CNY"),
    ]
    for case in bad_creates:
        for dry_flag, conf_flag in ((True, False), (False, True)):
            with pytest.raises(ManualHoldingError) as ce:
                svc.create_holding(
                    account_id="lx",
                    broker="华泰",
                    quantity="100.00",
                    dry_run=dry_flag,
                    confirm=conf_flag,
                    **case,
                )
            assert ce.value.code == "INVALID_HOLDING_PAYLOAD"
            assert ce.value.status_code == 422

        with pytest.raises(ManualHoldingError) as be:
            svc.batch_snapshot(
                account_id="lx",
                broker="华泰",
                items=[{
                    "asset_id": case["asset_id"],
                    "asset_name": case["asset_name"],
                    "asset_type": case["asset_type"].value,
                    "quantity": "100.00",
                    "currency": case["currency"],
                }],
                snapshot_as_of="2026-07-26",
                dry_run=True,
            )
        assert be.value.code == "INVALID_HOLDING_PAYLOAD"

    assert storage.get_write_seq() == seq_before

    # Valid rows created, then PATCH attempts to corrupt cash identity/currency -> rejected!
    valid_cash = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="100.00",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )["holding"]
    valid_stock = svc.create_holding(
        account_id="lx",
        broker="华泰",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        quantity="10",
        currency="USD",
        dry_run=False,
        confirm=True,
    )["holding"]

    with pytest.raises(ManualHoldingError) as p1:
        svc.update_holding(
            valid_cash["record_id"],
            expected_row_version=1,
            currency="USD",
            dry_run=False,
            confirm=True,
        )
    assert p1.value.code == "INVALID_HOLDING_PAYLOAD"

    with pytest.raises(ManualHoldingError) as p2:
        svc.update_holding(
            valid_cash["record_id"],
            expected_row_version=1,
            asset_type=AssetType.A_STOCK,
            dry_run=False,
            confirm=True,
        )
    assert p2.value.code == "INVALID_HOLDING_PAYLOAD"

    with pytest.raises(ManualHoldingError) as p3:
        svc.update_holding(
            valid_stock["record_id"],
            expected_row_version=1,
            asset_type=AssetType.CASH,
            dry_run=False,
            confirm=True,
        )
    assert p3.value.code == "INVALID_HOLDING_PAYLOAD"

    # Subsequent valid cash flows on 华泰 and 中信 both discover cleanly without 202 pending_scan!
    class _Cal:
        def get_trading_day_status(self, d):
            return {"is_trading_day": True, "date": d.isoformat()}

    eff_svc = CashFlowEffectService(storage=storage, store=effect_store, calendar=_Cal())
    api = CashFlowApiService(
        storage=storage,
        evidence_store=ev,
        effect_store=effect_store,
        effect_service=eff_svc,
    )
    cf_ht = api.create_cash_flow(
        account="lx",
        broker="华泰",
        flow_date="2026-07-26",
        amount="50.00",
        currency="CNY",
        client_request_id="req-r04-ht",
        dry_run=False,
        confirm=True,
    )
    cf_zx = api.create_cash_flow(
        account="lx",
        broker="中信",
        flow_date="2026-07-26",
        amount="60.00",
        currency="CNY",
        client_request_id="req-r04-zx",
        dry_run=False,
        confirm=True,
    )
    assert cf_ht["status_code"] == 201
    assert cf_ht["discovery_status"] == "discovered"
    assert cf_ht["effect"] is not None
    assert cf_zx["status_code"] == 201
    assert cf_zx["discovery_status"] == "discovered"
    assert cf_zx["effect"] is not None


def test_r03_option_multiplier_integer_qty_and_pending_asset_contract_integrity(tmp_path):
    """Finding 03 / R03: Options require positive integer multiplier & integer contracts; reserved CNY-FUTU-PENDING requires other/CNY; legacy anomalous rows disclose gaps instead of silently pricing as complete."""
    from src.app.account_group_service import AccountGroupService
    from src.app.valuation_service import ValuationService
    from src.domain.group_aggregation import ValuationRow, aggregate_group_holdings
    from src.models import PriceCache

    storage, _ev, _eff, svc = _setup_manual(tmp_path)

    # Seed offline quote of 5 CNY for option testing
    for code in ("AAPL260918C200", "OPT_LEGACY_NOMULT", "OPT_LEGACY_FRAC"):
        storage.save_price(
            PriceCache(
                asset_id=code,
                asset_name=code,
                price=5.0,
                currency="CNY",
                cny_price=5.0,
                exchange_rate=1.0,
                data_source="offline_test",
            )
        )

    # 1. Valid option creation (2 contracts * 100 multiplier * 5 CNY = 1000.00)
    opt = svc.create_holding(
        account_id="lx",
        broker="IBKR",
        asset_id="AAPL260918C200",
        asset_name="AAPL Call",
        asset_type=AssetType.OPTION,
        quantity="2",
        currency="CNY",
        contract_multiplier=100,
        dry_run=False,
        confirm=True,
    )["holding"]
    assert opt["contract_multiplier"] == 100

    ag = AccountGroupService(storage=storage, futu_profiles={})
    ov0 = ag.get_adhoc_group_overview(["lx"])
    assert ov0["valuation_completeness"]["status"] == "complete"
    assert ov0["total_value_cny"] == "1000.00"

    seq_before = storage.get_write_seq()

    # 2. PATCH clearing option multiplier (None or "") or setting fractional qty -> rejected 422 on preview & confirm, ZERO writes!
    for bad_patch in (
        {"contract_multiplier": None},
        {"contract_multiplier": ""},
        {"quantity": "1.5"},
    ):
        for dry_flag, conf_flag in ((True, False), (False, True)):
            with pytest.raises(ManualHoldingError) as perr:
                svc.update_holding(
                    opt["record_id"],
                    expected_row_version=1,
                    dry_run=dry_flag,
                    confirm=conf_flag,
                    **bad_patch,
                )
            assert perr.value.code == "INVALID_HOLDING_PAYLOAD"
            assert perr.value.status_code == 422

    # 3. Create / batch_snapshot option missing multiplier, fractional contracts, or reserved pending asset wrong type/currency -> rejected 422!
    bad_creates = [
        # Missing / empty option contract_multiplier
        dict(asset_id="OPT_NO_MULT", asset_name="Opt", asset_type=AssetType.OPTION, quantity="2", currency="CNY", contract_multiplier=None),
        dict(asset_id="OPT_EMPTY_MULT", asset_name="Opt", asset_type=AssetType.OPTION, quantity="2", currency="CNY", contract_multiplier=""),
        # Fractional option quantity
        dict(asset_id="OPT_FRAC", asset_name="Opt", asset_type=AssetType.OPTION, quantity="1.5", currency="CNY", contract_multiplier=100),
        # Reserved pending asset_id written as option / cash / wrong currency / wrong case
        dict(asset_id="CNY-FUTU-PENDING", asset_name="Pending as Opt", asset_type=AssetType.OPTION, quantity="2", currency="CNY", contract_multiplier=100),
        dict(asset_id="CNY-FUTU-PENDING", asset_name="Pending as Cash", asset_type=AssetType.CASH, quantity="2", currency="CNY", contract_multiplier=None),
        dict(asset_id="CNY-FUTU-PENDING", asset_name="Pending USD", asset_type=AssetType.OTHER, quantity="2", currency="USD", contract_multiplier=None),
        dict(asset_id="cny-futu-pending", asset_name="Pending Lower", asset_type=AssetType.OTHER, quantity="2", currency="CNY", contract_multiplier=None),
    ]
    for case in bad_creates:
        for dry_flag, conf_flag in ((True, False), (False, True)):
            with pytest.raises(ManualHoldingError) as cerr:
                svc.create_holding(
                    account_id="lx",
                    broker="IBKR",
                    dry_run=dry_flag,
                    confirm=conf_flag,
                    **case,
                )
            assert cerr.value.code == "INVALID_HOLDING_PAYLOAD"
            assert cerr.value.status_code == 422

        with pytest.raises(ManualHoldingError) as berr:
            svc.batch_snapshot(
                account_id="lx",
                broker="IBKR",
                items=[{
                    "asset_id": case["asset_id"],
                    "asset_name": case["asset_name"],
                    "asset_type": case["asset_type"].value,
                    "quantity": case["quantity"],
                    "currency": case["currency"],
                    "contract_multiplier": case["contract_multiplier"],
                }],
                snapshot_as_of="2026-07-26",
                dry_run=True,
            )
        assert berr.value.code == "INVALID_HOLDING_PAYLOAD"
        assert berr.value.status_code == 422

    # Zero writes occurred from all rejected previews/confirms; overview still 1000.00!
    assert storage.get_write_seq() == seq_before
    ov1 = ag.get_adhoc_group_overview(["lx"])
    assert ov1["valuation_completeness"]["status"] == "complete"
    assert ov1["total_value_cny"] == "1000.00"

    # 4. PATCH non-option -> option without multiplier or with fractional qty rejected; PATCH valid pending -> option/USD rejected
    stock = svc.create_holding(
        account_id="lx",
        broker="IBKR",
        asset_id="NVDA",
        asset_name="Nvidia",
        asset_type=AssetType.US_STOCK,
        quantity="1.5",
        currency="USD",
        dry_run=False,
        confirm=True,
    )["holding"]
    with pytest.raises(ManualHoldingError) as s_err1:
        svc.update_holding(stock["record_id"], expected_row_version=1, asset_type=AssetType.OPTION, dry_run=False, confirm=True)
    assert s_err1.value.code == "INVALID_HOLDING_PAYLOAD"
    with pytest.raises(ManualHoldingError) as s_err2:
        svc.update_holding(
            stock["record_id"],
            expected_row_version=1,
            asset_type=AssetType.OPTION,
            contract_multiplier=100,
            dry_run=False,
            confirm=True,
        )
    assert s_err2.value.code == "INVALID_HOLDING_PAYLOAD"

    pending_ok = svc.create_holding(
        account_id="lx",
        broker="IBKR",
        asset_id="CNY-FUTU-PENDING",
        asset_name="在途资产",
        asset_type=AssetType.OTHER,
        quantity="25.50",
        currency="CNY",
        dry_run=False,
        confirm=True,
    )["holding"]
    with pytest.raises(ManualHoldingError) as pend_err1:
        svc.update_holding(
            pending_ok["record_id"],
            expected_row_version=1,
            asset_type=AssetType.OPTION,
            contract_multiplier=100,
            dry_run=False,
            confirm=True,
        )
    assert pend_err1.value.code == "INVALID_HOLDING_PAYLOAD"
    with pytest.raises(ManualHoldingError) as pend_err2:
        svc.update_holding(
            pending_ok["record_id"],
            expected_row_version=1,
            currency="USD",
            dry_run=False,
            confirm=True,
        )
    assert pend_err2.value.code == "INVALID_HOLDING_PAYLOAD"

    # Existing ValuationService.calculate_normalized_valuation accepts all persisted valid rows without contract error!
    from src.portfolio import PortfolioManager

    val_svc = ValuationService(
        manager=PortfolioManager(storage=storage, price_fetcher=None),
        storage=storage,
        price_fetcher=None,
    )
    norm_val = val_svc.calculate_normalized_valuation(
        account="lx",
        fetch_prices=False,
        price_snapshot={},
    )
    assert norm_val is not None

    # 5. Legacy anomalous DB rows MUST disclose valuation gap (NEVER silently price by 1 or amplify pending as complete!)
    for acc_id, sql_vals, expected_code in (
        (
            "leg_opt_nomult",
            "('h_leg_1', 'leg_opt_nomult', 'IBKR', 'OPT_LEGACY_NOMULT', 'Bad Opt', 'option', '2', NULL, NULL, 'CNY', '美股', '科技', '[]', 'feishu_import', 1, '2026-07-26', '2026-07-26', '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z')",
            "OPT_LEGACY_NOMULT",
        ),
        (
            "leg_opt_frac",
            "('h_leg_2', 'leg_opt_frac', 'IBKR', 'OPT_LEGACY_FRAC', 'Frac Opt', 'option', '1.5', NULL, 100, 'CNY', '美股', '科技', '[]', 'feishu_import', 1, '2026-07-26', '2026-07-26', '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z')",
            "OPT_LEGACY_FRAC",
        ),
        (
            "leg_pend_opt",
            "('h_leg_3', 'leg_pend_opt', 'IBKR', 'CNY-FUTU-PENDING', 'Bad Pending', 'option', '2', NULL, 100, 'CNY', '其他', '其他', '[]', 'feishu_import', 1, '2026-07-26', '2026-07-26', '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z')",
            "CNY-FUTU-PENDING",
        ),
    ):
        storage.accounts.create_account(account_id=acc_id, display_name=acc_id, sync_mode="manual")
        with storage.connection_manager.write_transaction() as conn:
            conn.execute(
                f"""
                INSERT INTO holdings(
                    record_id, account, broker, asset_id, asset_name, asset_type,
                    quantity, avg_cost, contract_multiplier, currency,
                    asset_class, industry, tag_json, data_source,
                    row_version, legacy_created_at, legacy_updated_at,
                    created_at_utc, updated_at_utc
                ) VALUES {sql_vals}
                """
            )
        ov_bad = ag.get_adhoc_group_overview([acc_id])
        assert ov_bad["total_value_cny"] is None
        assert ov_bad["valuation_completeness"]["status"] == "unavailable"
        assert ov_bad["valuation_completeness"]["unpriced_holding_count"] == 1
        assert expected_code in ov_bad["valuation_completeness"]["missing_price_codes"]

    # 5b. Legacy REAL non-integer contract_multiplier (1.5) in SQLite MUST NOT be truncated via int(1.5) -> 1!
    storage.save_price(
        PriceCache(
            asset_id="OPT_LEGACY_REALMULT",
            asset_name="OPT_LEGACY_REALMULT",
            price=5.0,
            currency="CNY",
            cny_price=5.0,
            exchange_rate=1.0,
            data_source="offline_test",
        )
    )
    storage.save_price(
        PriceCache(
            asset_id="OPT_INT_FLOATMULT",
            asset_name="OPT_INT_FLOATMULT",
            price=5.0,
            currency="CNY",
            cny_price=5.0,
            exchange_rate=1.0,
            data_source="offline_test",
        )
    )
    storage.accounts.create_account(account_id="leg_opt_realmult", display_name="leg_opt_realmult", sync_mode="manual")
    storage.accounts.create_account(account_id="ok_opt_floatint", display_name="ok_opt_floatint", sync_mode="manual")
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO holdings(
                record_id, account, broker, asset_id, asset_name, asset_type,
                quantity, avg_cost, contract_multiplier, currency,
                asset_class, industry, tag_json, data_source,
                row_version, legacy_created_at, legacy_updated_at,
                created_at_utc, updated_at_utc
            ) VALUES (
                'h_leg_real', 'leg_opt_realmult', 'IBKR', 'OPT_LEGACY_REALMULT', 'Real Mult Opt', 'option',
                '2', NULL, 1.5, 'CNY', '美股', '科技', '[]', 'feishu_import',
                1, '2026-07-26', '2026-07-26', '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO holdings(
                record_id, account, broker, asset_id, asset_name, asset_type,
                quantity, avg_cost, contract_multiplier, currency,
                asset_class, industry, tag_json, data_source,
                row_version, legacy_created_at, legacy_updated_at,
                created_at_utc, updated_at_utc
            ) VALUES (
                'h_ok_fint', 'ok_opt_floatint', 'IBKR', 'OPT_INT_FLOATMULT', 'Float Int Opt', 'option',
                '2', NULL, 100.0, 'CNY', '美股', '科技', '[]', 'feishu_import',
                1, '2026-07-26', '2026-07-26', '2026-07-26T00:00:00Z', '2026-07-26T00:00:00Z'
            )
            """
        )
    with storage.connection_manager.read_connection() as conn:
        raw_check = conn.execute(
            "SELECT typeof(contract_multiplier), contract_multiplier FROM holdings WHERE record_id = 'h_leg_real'"
        ).fetchone()
        assert raw_check[0] == "real"
        assert raw_check[1] == 1.5
    projected_real = storage.holdings.list_holding_decimal_rows(account="leg_opt_realmult")
    assert len(projected_real) == 1
    assert projected_real[0]["contract_multiplier"] == 1.5

    # Single-account overview: MUST disclose gap (unavailable / total=None / missing_price_codes), NEVER 10.00/complete
    ov_real_single = ag.get_adhoc_group_overview(["leg_opt_realmult"])
    assert ov_real_single["total_value_cny"] is None
    assert ov_real_single["valuation_completeness"]["status"] == "unavailable"
    assert ov_real_single["valuation_completeness"]["priced_holding_count"] == 0
    assert ov_real_single["valuation_completeness"]["unpriced_holding_count"] == 1
    assert "OPT_LEGACY_REALMULT" in ov_real_single["valuation_completeness"]["missing_price_codes"]

    # Mixed group with valid option account (100.0 -> 100) + legacy 1.5 row -> partial & total=None
    ov_ok_floatint = ag.get_adhoc_group_overview(["ok_opt_floatint"])
    assert ov_ok_floatint["valuation_completeness"]["status"] == "complete"
    assert ov_ok_floatint["total_value_cny"] == "1000.00"

    ov_real_mixed = ag.get_adhoc_group_overview(["ok_opt_floatint", "leg_opt_realmult"])
    assert ov_real_mixed["total_value_cny"] is None
    assert ov_real_mixed["valuation_completeness"]["status"] == "partial"
    assert ov_real_mixed["valuation_completeness"]["priced_holding_count"] == 1
    assert ov_real_mixed["valuation_completeness"]["unpriced_holding_count"] == 1
    assert "OPT_LEGACY_REALMULT" in ov_real_mixed["valuation_completeness"]["missing_price_codes"]

    # Manual update on legacy 1.5 row: refusing untouched multiplier; allowing explicit repair to 100
    with pytest.raises(NumericDomainError) as real_patch_err:
        svc.update_holding(
            "h_leg_real",
            expected_row_version=1,
            asset_name="Still Bad Mult",
            dry_run=False,
            confirm=True,
        )
    assert real_patch_err.value.code == "NUMERIC_PRECISION_EXCEEDED"
    repaired = svc.update_holding(
        "h_leg_real",
        expected_row_version=1,
        contract_multiplier=100,
        dry_run=False,
        confirm=True,
    )["after"]
    assert repaired["contract_multiplier"] == 100
    ov_repaired = ag.get_adhoc_group_overview(["leg_opt_realmult"])
    assert ov_repaired["valuation_completeness"]["status"] == "complete"
    assert ov_repaired["total_value_cny"] == "1000.00"

    # Direct domain aggregation also marks missing-multiplier option & mis-typed pending asset as unpriced/incomplete!
    direct_bad = aggregate_group_holdings([
        ValuationRow(
            account="a1",
            broker="IBKR",
            asset_id="OPT_NOMULT",
            asset_name="Opt No Mult",
            asset_type="option",
            currency="CNY",
            quantity=Decimal("2"),
            cny_price=Decimal("5"),
            contract_multiplier=None,
        ),
        ValuationRow(
            account="a1",
            broker="IBKR",
            asset_id="CNY-FUTU-PENDING",
            asset_name="Pending Mis-typed",
            asset_type="option",
            currency="CNY",
            quantity=Decimal("2"),
            cny_price=Decimal("1"),
            contract_multiplier=100,
        ),
    ])
    assert direct_bad["total_value_cny"] is None
    assert direct_bad["valuation_completeness"]["status"] == "unavailable"
    assert direct_bad["valuation_completeness"]["unpriced_holding_count"] == 2
    assert set(direct_bad["valuation_completeness"]["missing_price_codes"]) == {
        "CNY-FUTU-PENDING",
        "OPT_NOMULT",
    }
