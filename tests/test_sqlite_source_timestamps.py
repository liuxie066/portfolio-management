import json
import pytest
from decimal import Decimal

from src.storage.sqlite import connection
from src.storage.sqlite.schema import SCHEMA_VERSION


def test_source_timestamp_types_and_milliseconds():
    assert SCHEMA_VERSION == 2
    for value in (
        1765900000123,
        1765900000123.0,
        "1765900000123",
        Decimal("1765900000123.123"),
    ):
        text, raw, note = connection.encode_source_timestamp(value)
        expected = format(value, "f") if isinstance(value, Decimal) else value
        assert json.loads(raw) == expected
        assert type(json.loads(raw)) is type(expected)
        assert text and note is None


def test_pending_fingerprint_legacy_null_is_absent():
    from src.storage.sqlite.repositories.cash_flow import (
        pending_cash_flow_row_fingerprint,
    )

    legacy = {"record_id": "row", "source_updated_at": "2026-12-17 01:02:03"}
    assert pending_cash_flow_row_fingerprint(
        legacy
    ) == pending_cash_flow_row_fingerprint(
        {**legacy, "source_updated_at_raw_json": None}
    )
    assert pending_cash_flow_row_fingerprint(
        legacy
    ) != pending_cash_flow_row_fingerprint(
        {**legacy, "source_updated_at_raw_json": "1765900000123"}
    )


def _create_v1(tmp_path):
    from src.storage.sqlite.connection import SqliteConnectionManager
    from src.storage.sqlite.migrations import MIGRATIONS, _split_ddl_statements

    manager = SqliteConnectionManager(tmp_path / "portfolio.sqlite3", data_dir=tmp_path)
    with manager.write_transaction() as conn:
        for sql in _split_ddl_statements(MIGRATIONS[0].sql):
            conn.execute(sql)
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?, ?, ?, ?)",
            (1, MIGRATIONS[0].migration_id, "v1", MIGRATIONS[0].checksum, "2026-12-17"),
        )
        for key, value in {
            "schema_version": "1",
            "write_seq": "42",
            "database_id": "stable",
            "created_at_utc": "2026-12-17",
        }.items():
            conn.execute(
                "INSERT INTO db_meta VALUES (?, ?, ?)", (key, value, "2026-12-17")
            )
    return manager


def test_v1_readonly_upgrade_and_legacy_pending_fingerprint(tmp_path):
    from src.storage.sqlite.migrations import apply_migrations, verify_schema_readonly

    manager = _create_v1(tmp_path)
    assert verify_schema_readonly(manager.db_path)["schema_version"] == 1
    result = apply_migrations(manager)
    assert result["applied_versions"] == [2]
    assert result["write_seq"] == 42
    assert result["database_id"] == "stable"
    assert verify_schema_readonly(manager.db_path)["schema_version"] == 2
    assert apply_migrations(manager)["applied_versions"] == []


def test_migration_refuses_missing_prefix_and_meta_drift(tmp_path):
    import pytest
    from src.storage.sqlite.migrations import MIGRATIONS, apply_migrations

    manager = _create_v1(tmp_path)
    with manager.write_transaction() as conn:
        conn.execute("DELETE FROM schema_migrations")
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?, ?, ?, ?)",
            (2, MIGRATIONS[1].migration_id, "v2", MIGRATIONS[1].checksum, "2026-12-17"),
        )
    with pytest.raises(RuntimeError, match="continuous prefix"):
        apply_migrations(manager)


def test_raw_decode_and_source_types_are_distinct():
    from datetime import date, datetime
    import pytest

    class _JsonFloatDecimal(Decimal):
        pass

    for value, expected in [
        (_JsonFloatDecimal("1765900000123.0"), 1765900000123.0),
        (Decimal("1.234"), "1.234"),
        (date(2026, 12, 17), "2026-12-17"),
        (datetime(2026, 12, 17, 1, 2, 3), "2026-12-17 01:02:03"),
    ]:
        text, raw, _ = connection.encode_source_timestamp(value)
        assert (
            connection.decode_source_timestamp(
                {"text": text, "raw": raw}, raw_col="raw", text_col="text"
            )
            == expected
        )
    assert (
        connection.decode_source_timestamp(
            {"text": "legacy"}, raw_col="raw", text_col="text"
        )
        == "legacy"
    )
    for bad in [True, float("nan"), Decimal("Infinity")]:
        with pytest.raises(ValueError):
            connection.encode_source_timestamp(bad)


def test_holding_writes_replace_imported_raw_timestamp_and_v1_compatibility(tmp_path):
    from src.models import Holding, AssetType
    from src.domain.holding_mutations import HoldingPatch
    from src.storage.sqlite.migrations import apply_migrations
    from src.storage.sqlite.storage import SqliteStorage

    for version in (1, 2):
        directory = tmp_path / str(version)
        manager = _create_v1(directory)
        if version == 2:
            apply_migrations(manager)
        storage = SqliteStorage(db_path=manager.db_path, data_dir=directory)
        holding = storage.upsert_holding(
            Holding(
                asset_id="AAPL",
                asset_name="Apple",
                asset_type=AssetType.US_STOCK,
                account="test",
                broker="IBKR",
                quantity=1,
                currency="USD",
            )
        )
        if version == 2:
            with manager.write_transaction() as conn:
                conn.execute(
                    "UPDATE holdings SET legacy_updated_at_raw_json = ? WHERE record_id = ?",
                    ("1765900000123", holding.record_id),
                )
            assert (
                storage.get_raw_holdings(record_id=holding.record_id)[0].raw_fields[
                    "updated_at"
                ]
                == 1765900000123
            )
        holding = storage.get_holding("AAPL", "test", broker="IBKR")
        changed = storage.apply_holding_patch(
            HoldingPatch.from_base(holding, quantity=2)
        )
        raw = storage.get_raw_holdings(record_id=changed.record_id)[0].raw_fields
        assert isinstance(raw["updated_at"], str)
        assert storage.update_holding_quantity(
            "AAPL", "test", -1, "IBKR"
        ).exact_quantity == Decimal(1)


def test_cash_flow_timestamp_roundtrip_v2_and_v1_writes(tmp_path):
    from datetime import date
    from src.domain.cash_flow_contracts import CompletedCashFlowFacts
    from src.storage.sqlite.migrations import apply_migrations
    from src.storage.sqlite.storage import SqliteStorage

    for version in (1, 2):
        directory = tmp_path / str(version)
        manager = _create_v1(directory)
        if version == 2:
            apply_migrations(manager)
        storage = SqliteStorage(db_path=manager.db_path, data_dir=directory)
        facts = CompletedCashFlowFacts.build(
            flow_date=date(2026, 12, 16),
            account="test",
            broker="IBKR",
            amount=Decimal("10"),
            currency="CNY",
            source="manual",
            updated_at=1765900000123,
        )
        storage.add_cash_flow(facts)
        updated = storage.get_raw_cash_flows(account="test")[0].raw_fields["updated_at"]
        assert updated == (
            1765900000123
            if version == 2
            else connection.encode_source_timestamp(1765900000123)[0]
        )


def test_v1_schema_ddl_checksum_is_unchanged():
    from src.storage.sqlite.migrations import MIGRATIONS

    assert (
        MIGRATIONS[0].checksum
        == "e6fd74699c1bc5bf37248bbb7d3df1999910c121420d347949f4e7f1074fef61"
    )


def test_v1_metadata_drift_is_not_silently_repaired(tmp_path):
    import pytest
    from src.storage.sqlite.migrations import apply_migrations

    manager = _create_v1(tmp_path)
    with manager.write_transaction() as conn:
        conn.execute("UPDATE db_meta SET value = '9' WHERE key = 'schema_version'")
    with pytest.raises(RuntimeError, match="schema_version mismatch"):
        apply_migrations(manager)
    with manager.read_connection() as conn:
        assert not connection._table_has_column(
            conn, "holdings", "legacy_updated_at_raw_json"
        )


@pytest.mark.parametrize("operation", ["readonly", "migrate"])
@pytest.mark.parametrize("damage", ["missing_table", "invalid_version"])
def test_schema_metadata_damage_uses_runtime_error(tmp_path, operation, damage):
    from src.storage.sqlite.migrations import apply_migrations, verify_schema_readonly

    manager = _create_v1(tmp_path)
    with manager.write_transaction() as conn:
        if damage == "missing_table":
            conn.execute("DROP TABLE db_meta")
        else:
            conn.execute(
                "UPDATE db_meta SET value = 'corrupt' WHERE key = 'schema_version'"
            )
    with pytest.raises(RuntimeError):
        (
            verify_schema_readonly(manager.db_path)
            if operation == "readonly"
            else apply_migrations(manager)
        )


def test_empty_database_schema_check_uses_runtime_error(tmp_path):
    import sqlite3
    from src.storage.sqlite.migrations import verify_schema_readonly

    path = tmp_path / "empty.sqlite3"
    sqlite3.connect(path).close()
    with pytest.raises(RuntimeError):
        verify_schema_readonly(path)


@pytest.mark.parametrize("value", [10**20, 10**400, -(10**20), float("inf")])
def test_extreme_source_timestamp_has_value_error(value):
    with pytest.raises(ValueError, match="invalid timestamp value"):
        connection.encode_source_timestamp(value)


def test_v1_manual_writes_and_nav_upsert_need_no_raw_columns(tmp_path):
    from datetime import date
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    from src.app.futu_sync_evidence import FutuSyncEvidenceStore
    from src.app.manual_holding_service import ManualHoldingService
    from src.models import AssetType, NAVHistory
    from src.storage.sqlite.storage import SqliteStorage
    from src.storage.sqlite.repositories.nav_history import upsert_nav_in_tx
    from src.storage.sqlite.migrations import verify_schema_readonly

    manager = _create_v1(tmp_path)
    storage = SqliteStorage(db_path=manager.db_path, data_dir=tmp_path)
    effects = CashFlowEffectStore.initialize(
        cutover_date=date(2026, 12, 1), db_path=tmp_path / "cash_flow_effects.sqlite3"
    )
    service = ManualHoldingService(
        storage=storage,
        evidence_store=FutuSyncEvidenceStore(root=tmp_path / "futu_sync_receipts"),
        effect_store=effects,
    )
    storage.accounts.create_account(account_id="test", display_name="Test")
    created = {}
    for asset_id in ("AAPL", "MSFT"):
        created[asset_id] = service.create_holding(
            account_id="test",
            broker="IBKR",
            asset_id=asset_id,
            asset_name=asset_id,
            asset_type=AssetType.US_STOCK,
            quantity="1",
            avg_cost="10.1234",
            currency="USD",
            dry_run=False,
            confirm=True,
        )["holding"]
    updated = service.update_holding(
        created["AAPL"]["record_id"],
        expected_row_version=1,
        quantity="2",
        dry_run=False,
        confirm=True,
    )
    assert updated["after"]["quantity"] == "2"
    items = [
        {
            "asset_id": asset_id,
            "asset_name": asset_id,
            "asset_type": "us_stock",
            "quantity": "3",
            "avg_cost": "10.1234",
            "currency": "USD",
        }
        for asset_id in ("AAPL", "NVDA")
    ]
    kwargs = dict(
        account_id="test",
        broker="IBKR",
        items=items,
        snapshot_as_of="2026-12-16",
        zero_missing_in_broker=True,
    )
    preview = service.batch_snapshot(**kwargs)
    assert preview["diff"]["create_count"] == 1
    assert preview["diff"]["update_count"] == 1
    assert preview["diff"]["zero_count"] == 1
    applied = service.batch_snapshot(
        **kwargs, dry_run=False, confirm=True, preview_hash=preview["preview_hash"]
    )
    assert applied["applied"] is True
    assert storage.get_holding("MSFT", "test", broker="IBKR").exact_quantity == 0
    nav = NAVHistory(
        date=date(2026, 12, 16), account="test", total_value=100, shares=100, nav=1
    )
    with manager.write_transaction() as conn:
        record_id, replaced = upsert_nav_in_tx(conn, nav, overwrite_existing=False)
        assert record_id and replaced is False
    with manager.write_transaction() as conn:
        same_id, replaced = upsert_nav_in_tx(conn, nav, overwrite_existing=True)
        assert same_id == record_id and replaced is True
    assert verify_schema_readonly(manager.db_path)["schema_version"] == 1
