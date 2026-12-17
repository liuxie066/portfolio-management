"""Contract, DDL redline, Decimal domain, FD-leak, and dual-backend parity tests for SqliteStorage."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Any

import pytest

from src import config
from src.domain.cash_flow_contracts import CompletedCashFlowFacts, RawCashFlowRecord
from src.domain.holding_mutations import (
    AmbiguousHoldingIdentityError,
    HoldingMutationConflictError,
    HoldingPatch,
    HoldingRepairPatch,
)
from src.domain.holdings import RawHoldingRecord
from src.feishu.errors import LegacyReadOnlyError
from src.feishu.repositories.nav_history_repository import NavHistoryReadIntegrityError
from src.feishu_storage import FeishuStorage
from src.local_cache import LocalPriceCache
from src.models import (
    AssetClass,
    AssetType,
    Holding,
    Industry,
    NAVHistory,
    PriceCache,
    Transaction,
    TransactionType,
)
from src.process_lock import host_quiesce_exclusive, host_quiesce_shared
from src.snapshot_models import HoldingSnapshot
from src.storage import (
    InitializableStorageProtocol,
    PortfolioStorageProtocol,
    create_storage,
)
from src.storage.sqlite import (
    NumericDomainError,
    SCHEMA_TABLES,
    SqliteStorage,
    verify_schema_readonly,
)


def _open_fd_count() -> int:
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            return len(os.listdir(fd_dir))
    return -1


def _make_sqlite_storage(tmp_path: Path, name: str = "portfolio.sqlite3") -> SqliteStorage:
    price_cache = LocalPriceCache(cache_file=tmp_path / "price_cache.json")
    return SqliteStorage(
        db_path=tmp_path / name,
        data_dir=tmp_path,
        local_price_cache=price_cache,
        auto_initialize=True,
    )


class _InMemoryFeishuClient:
    """Minimal in-memory Feishu client for dual-backend contract parity checks."""

    def __init__(self) -> None:
        self._tables: dict[str, dict[str, dict[str, Any]]] = {
            "holdings": {},
            "cash_flow": {},
            "nav_history": {},
            "holdings_snapshot": {},
            "transactions": {},
        }
        self._seq = 0

    def _next_id(self, table: str) -> str:
        self._seq += 1
        return f"rec_{table}_{self._seq}"

    def list_records(self, table: str, filter_str=None, field_names=None, **_kwargs):
        rows = list(self._tables.get(table, {}).values())
        if filter_str:
            # Simple parser for equality filters used in FeishuStorage
            for cond in filter_str.split("&&"):
                for sub in cond.split(" AND "):
                    sub = sub.strip()
                    if "=" in sub and ">=" not in sub and "<=" not in sub:
                        left, right = sub.split("=", 1)
                        field = left.split("[", 1)[1].split("]", 1)[0]
                        val = right.strip().strip('"')
                        rows = [r for r in rows if str(r["fields"].get(field) or "") == val]
        return [{"record_id": r["record_id"], "fields": dict(r["fields"])} for r in rows]

    def get_record_strict(self, table: str, record_id: str, **_kwargs):
        row = self._tables.get(table, {}).get(record_id)
        if row is None:
            from src.feishu.errors import FeishuRecordNotFoundError

            raise FeishuRecordNotFoundError(table, record_id)
        return {"record_id": row["record_id"], "fields": dict(row["fields"])}

    def create_record(self, table: str, fields: dict[str, Any]):
        rid = self._next_id(table)
        row = {"record_id": rid, "fields": dict(fields)}
        self._tables[table][rid] = row
        return {"record_id": rid, "fields": dict(fields)}

    def update_record(self, table: str, record_id: str, fields: dict[str, Any]):
        row = self._tables[table][record_id]
        row["fields"].update(fields)
        return {"record_id": record_id, "fields": dict(row["fields"])}

    def delete_record(self, table: str, record_id: str) -> bool:
        return self._tables[table].pop(record_id, None) is not None

    def batch_create_records(self, table: str, records: list[dict[str, Any]]):
        return [self.create_record(table, r["fields"]) for r in records]

    def batch_update_records(self, table: str, records: list[dict[str, Any]]):
        return [self.update_record(table, r["record_id"], r["fields"]) for r in records]

    def batch_delete_records(self, table: str, record_ids: list[str]) -> int:
        return sum(1 for rid in record_ids if self.delete_record(table, rid))

    def _get_table_config(self, table: str):
        if table not in self._tables:
            raise ValueError(f"table {table} not configured")
        return ("app_tok", f"tbl_{table}")


def test_sqlite_schema_tables_pragmas_permissions_and_indexes(tmp_path):
    storage = _make_sqlite_storage(tmp_path)
    assert isinstance(storage, PortfolioStorageProtocol)
    assert isinstance(storage, InitializableStorageProtocol)
    assert storage.backend_name == "sqlite"
    assert storage.supports_atomic_nav_snapshot is True

    # File permissions must be 0600
    mode = stat.S_IMODE(storage.db_path.stat().st_mode)
    assert mode == 0o600

    # Verify all 12 tables and key indexes exist
    with storage.connection_manager.read_connection() as conn:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert set(SCHEMA_TABLES).issubset(tables)

        indexes = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert "idx_cash_flow_manual_scope" in indexes
        assert "idx_effect_apply_receipts_futu_posting" in indexes
        assert "idx_nav_history_account_date_desc" in indexes

        # Verify idx_cash_flow_manual_scope columns are exactly (account, flow_date, currency)
        cols = [
            row["name"]
            for row in conn.execute("PRAGMA index_info('idx_cash_flow_manual_scope')").fetchall()
        ]
        assert cols == ["account", "flow_date", "currency"]

    # Verify write pragmas (WAL, synchronous=FULL(2), foreign_keys=ON(1))
    with storage.connection_manager.write_transaction() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    # Independent readonly verification
    verified = verify_schema_readonly(storage.db_path)
    assert verified["ok"] is True
    assert verified["schema_version"] == 1
    assert verified["write_seq"] == 0


def test_ddl_rejects_null_or_blank_pks_missing_digest_and_bad_futu_posting(tmp_path):
    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")

    # 1. NULL and whitespace-only PKs rejected across primary tables
    with storage.connection_manager.write_transaction() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO accounts(account_id, display_name, created_at_utc, updated_at_utc) "
                "VALUES (NULL, 'Bad', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO accounts(account_id, display_name, created_at_utc, updated_at_utc) "
                "VALUES ('   ', 'Bad', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO holdings(record_id, account, broker, asset_id, asset_name, asset_type, "
                "quantity, currency, created_at_utc, updated_at_utc) "
                "VALUES ('  ', 'lx', 'IBKR', 'AAPL', 'Apple', 'us_stock', '1', 'USD', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO cash_flow(record_id, flow_date, account, broker, amount, currency, "
                "created_at_utc, updated_at_utc) "
                "VALUES (NULL, '2026-01-01', 'lx', 'IBKR', '100', 'CNY', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO nav_history(record_id, account, date, total_value, shares, nav, "
                "created_at_utc, updated_at_utc) "
                "VALUES ('', 'lx', '2026-01-01', '100', '100', '1', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )

    # 2. cash_flow client_request_id without 64-hex request_digest rejected
    with storage.connection_manager.write_transaction() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO cash_flow(record_id, flow_date, account, broker, amount, currency, "
                "client_request_id, request_digest, created_at_utc, updated_at_utc) "
                "VALUES ('cf_bad_1', '2026-01-01', 'lx', 'IBKR', '100', 'CNY', "
                "'req-1', NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO cash_flow(record_id, flow_date, account, broker, amount, currency, "
                "client_request_id, request_digest, created_at_utc, updated_at_utc) "
                "VALUES ('cf_bad_2', '2026-01-01', 'lx', 'IBKR', '100', 'CNY', "
                "'req-2', 'short', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )

    # 3. effect_apply_receipts half-null, blank, and duplicate futu_posting rejected
    valid_hash = hashlib.sha256(b"preview").hexdigest()
    with storage.connection_manager.write_transaction() as conn:
        # Half-null rejected
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO effect_apply_receipts(effect_id, effect_version, preview_hash, "
                "targets_applied_json, futu_posting_account, futu_posting_reference, applied_at_utc) "
                "VALUES ('eff_1', 1, ?, '[]', 'lx', NULL, '2026-01-01T00:00:00Z')",
                (valid_hash,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO effect_apply_receipts(effect_id, effect_version, preview_hash, "
                "targets_applied_json, futu_posting_account, futu_posting_reference, applied_at_utc) "
                "VALUES ('eff_2', 1, ?, '[]', NULL, 'REF-1', '2026-01-01T00:00:00Z')",
                (valid_hash,),
            )
        # Blank futu_posting rejected
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO effect_apply_receipts(effect_id, effect_version, preview_hash, "
                "targets_applied_json, futu_posting_account, futu_posting_reference, applied_at_utc) "
                "VALUES ('eff_3', 1, ?, '[]', 'lx', '   ', '2026-01-01T00:00:00Z')",
                (valid_hash,),
            )
        # Multiple (NULL, NULL) rows allowed
        conn.execute(
            "INSERT INTO effect_apply_receipts(effect_id, effect_version, preview_hash, "
            "targets_applied_json, futu_posting_account, futu_posting_reference, applied_at_utc) "
            "VALUES ('eff_null_1', 1, ?, '[]', NULL, NULL, '2026-01-01T00:00:00Z')",
            (valid_hash,),
        )
        conn.execute(
            "INSERT INTO effect_apply_receipts(effect_id, effect_version, preview_hash, "
            "targets_applied_json, futu_posting_account, futu_posting_reference, applied_at_utc) "
            "VALUES ('eff_null_2', 1, ?, '[]', NULL, NULL, '2026-01-01T00:00:00Z')",
            (valid_hash,),
        )
        # First non-null futu_posting succeeds; duplicate (account, reference) rejected!
        conn.execute(
            "INSERT INTO effect_apply_receipts(effect_id, effect_version, preview_hash, "
            "targets_applied_json, futu_posting_account, futu_posting_reference, applied_at_utc) "
            "VALUES ('eff_fp_1', 1, ?, '[]', 'lx', 'FT-2026-001', '2026-01-01T00:00:00Z')",
            (valid_hash,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO effect_apply_receipts(effect_id, effect_version, preview_hash, "
                "targets_applied_json, futu_posting_account, futu_posting_reference, applied_at_utc) "
                "VALUES ('eff_fp_2', 1, ?, '[]', 'lx', 'FT-2026-001', '2026-01-01T00:00:00Z')",
                (valid_hash,),
            )


def test_bounded_decimal_precision_lossless_and_out_of_domain_422(tmp_path):
    storage = _make_sqlite_storage(tmp_path)

    # Valid 12-decimal-place holding quantity + 8-decimal-place avg_cost (no float truncation!)
    exact_qty = Decimal("123456789012.123456789012")
    exact_cost = Decimal("999999999.12345678")
    created = storage.holdings.create_holding_decimal(
        account="lx",
        broker="IBKR",
        asset_id="000001",
        asset_name="Precision Fund",
        asset_type="fund",
        quantity=exact_qty,
        avg_cost=exact_cost,
        currency="CNY",
    )
    assert created["quantity"] == exact_qty
    assert created["quantity_text"] == "123456789012.123456789012"
    assert created["avg_cost"] == exact_cost
    assert created["avg_cost_text"] == "999999999.12345678"
    assert created["row_version"] == 1

    fetched = storage.holdings.get_holding_decimal_row(created["record_id"])
    assert fetched is not None
    assert fetched["quantity"] == exact_qty
    assert fetched["avg_cost"] == exact_cost

    # Updating increments row_version atomically in SQL and enforces expected_row_version
    updated = storage.holdings.update_holding_decimal(
        created["record_id"],
        expected_row_version=1,
        quantity=Decimal("0.000000000001"),
    )
    assert updated["row_version"] == 2
    assert updated["quantity"] == Decimal("0.000000000001")
    with pytest.raises(HoldingMutationConflictError):
        storage.holdings.update_holding_decimal(
            created["record_id"],
            expected_row_version=1,
            quantity=Decimal("1"),
        )

    # Out-of-domain scale > 12 rejected with 422 NUMERIC_PRECISION_EXCEEDED
    with pytest.raises(NumericDomainError) as exc_scale:
        storage.holdings.create_holding_decimal(
            account="lx",
            broker="IBKR",
            asset_id="000002",
            asset_name="Too Precise",
            asset_type="fund",
            quantity=Decimal("0.0000000000001"),
            currency="CNY",
        )
    assert exc_scale.value.status_code == 422
    assert exc_scale.value.code == "NUMERIC_PRECISION_EXCEEDED"

    # Magnitude >= 10^12 rejected
    with pytest.raises(NumericDomainError) as exc_mag:
        storage.holdings.create_holding_decimal(
            account="lx",
            broker="IBKR",
            asset_id="000003",
            asset_name="Too Big",
            asset_type="a_stock",
            quantity=Decimal("1000000000000"),
            currency="CNY",
        )
    assert exc_mag.value.code == "NUMERIC_PRECISION_EXCEEDED"

    # avg_cost scale > 8 or >= 10^9 or negative rejected
    for bad_cost in (Decimal("1.123456789"), Decimal("1000000000"), Decimal("-1")):
        with pytest.raises(NumericDomainError) as exc_cost:
            storage.holdings.create_holding_decimal(
                account="lx",
                broker="IBKR",
                asset_id="000004",
                asset_name="Bad Cost",
                asset_type="a_stock",
                quantity=Decimal("10"),
                avg_cost=bad_cost,
                currency="CNY",
            )
        assert exc_cost.value.code == "NUMERIC_PRECISION_EXCEEDED"

    # contract_multiplier out of [1, 10^6] rejected
    for bad_mult in (0, -5, 1_000_001):
        with pytest.raises(NumericDomainError) as exc_mult:
            storage.holdings.create_holding_decimal(
                account="lx",
                broker="IBKR",
                asset_id="US.AAPL260619C200000",
                asset_name="AAPL Call",
                asset_type="option",
                quantity=Decimal("1"),
                contract_multiplier=bad_mult,
                currency="USD",
            )
        assert exc_mult.value.code == "NUMERIC_PRECISION_EXCEEDED"

    # Cash/MMF/pending holding with > 2 decimal places rejected with 422 CASH_PRECISION_EXCEEDED
    for asset_id, asset_type in (
        ("CNY-CASH", "cash"),
        ("CNY-MMF", "mmf"),
        ("CNY-FUTU-PENDING", "other"),
    ):
        with pytest.raises(NumericDomainError) as exc_cash:
            storage.holdings.create_holding_decimal(
                account="lx",
                broker="IBKR",
                asset_id=asset_id,
                asset_name=asset_id,
                asset_type=asset_type,
                quantity=Decimal("100.001"),
                currency="CNY",
            )
        assert exc_cash.value.status_code == 422
        assert exc_cash.value.code == "CASH_PRECISION_EXCEEDED"


def test_dual_backend_contract_parity_holdings_cash_flow_nav_snapshots_and_tx(tmp_path):
    sqlite_storage = _make_sqlite_storage(tmp_path / "sql")
    feishu_storage = FeishuStorage(
        client=_InMemoryFeishuClient(),
        local_price_cache=LocalPriceCache(cache_file=tmp_path / "feishu_prices.json"),
    )

    for backend in (feishu_storage, sqlite_storage):
        # 1. Holdings upsert, patch, replace, bulk, cash fresh, repair, delete
        h1 = backend.upsert_holding(
            Holding(
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                asset_type=AssetType.CASH,
                account="lx",
                broker="IBKR",
                quantity=1000.50,
                currency="CNY",
                asset_class=AssetClass.CASH,
                industry=Industry.CASH,
            )
        )
        assert h1.record_id
        assert h1.quantity == 1000.50

        h1_added = backend.upsert_holding(
            Holding(
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                asset_type=AssetType.CASH,
                account="lx",
                broker="IBKR",
                quantity=250.25,
                currency="CNY",
            )
        )
        assert h1_added.record_id == h1.record_id
        assert h1_added.quantity == 1250.75

        raw_holdings = backend.get_raw_holdings(account="lx")
        assert len(raw_holdings) == 1
        assert isinstance(raw_holdings[0], RawHoldingRecord)
        assert raw_holdings[0].source == backend.backend_name
        converted = backend.convert_raw_holdings(raw_holdings)
        assert len(converted) == 1 and converted[0].quantity == 1250.75

        patched = backend.apply_holding_patch(HoldingPatch.from_base(h1_added, quantity=1300.00))
        assert patched.quantity == 1300.00

        cash_rows = backend.get_cash_holdings_fresh(account="lx")
        assert len(cash_rows) == 1 and cash_rows[0].quantity == 1300.00

        repaired = backend.patch_holding_record(
            HoldingRepairPatch.from_raw(
                backend.get_raw_holdings(record_id=patched.record_id)[0],
                {"asset_name": "现金人民币"},
            )
        )
        assert repaired.raw_fields["asset_name"] == "现金人民币"

        # Ambiguous broker lookup raises AmbiguousHoldingIdentityError
        backend.upsert_holdings_bulk(
            [
                Holding(
                    asset_id="AAPL",
                    asset_name="Apple",
                    asset_type=AssetType.US_STOCK,
                    account="lx",
                    broker="IBKR",
                    quantity=10.0,
                    avg_cost=180.0,
                    currency="USD",
                ),
                Holding(
                    asset_id="AAPL",
                    asset_name="Apple",
                    asset_type=AssetType.US_STOCK,
                    account="lx",
                    broker="富途",
                    quantity=5.0,
                    avg_cost=185.0,
                    currency="USD",
                ),
            ],
            mode="replace",
        )
        with pytest.raises(AmbiguousHoldingIdentityError):
            backend.get_holding("AAPL", "lx")
        assert backend.get_holding("AAPL", "lx", broker="IBKR").quantity == 10.0

        # Zero delete
        zeroed = backend.update_holding_quantity("AAPL", "lx", -5.0, "富途")
        assert zeroed.quantity == 0.0
        assert backend.delete_holding_if_zero("AAPL", "lx", "富途") is True
        assert backend.get_holding_fresh("AAPL", "lx", "富途") is None

        # 2. Cash flow add, idempotent replay, raw records, aggs, duplicates
        facts = CompletedCashFlowFacts.build(
            flow_date=date(2026, 3, 10),
            account="lx",
            broker="IBKR",
            amount=Decimal("5000.00"),
            currency="CNY",
            source="manual",
        )
        cf1 = backend.add_cash_flow(facts)
        assert cf1.record_id
        assert cf1.was_replayed is False
        cf_replay = backend.add_cash_flow(facts)
        assert cf_replay.record_id == cf1.record_id
        assert cf_replay.was_replayed is True

        raw_cfs = backend.get_raw_cash_flows(account="lx", require_complete=True)
        assert len(raw_cfs) == 1
        assert isinstance(raw_cfs[0], RawCashFlowRecord)
        assert raw_cfs[0].source == backend.backend_name
        assert backend.get_total_cash_flow_cny("lx") == 5000.0
        assert backend.audit_cash_flow_duplicates(account="lx")["duplicate_group_count"] == 0

        # 3. NAV history + lossless details.finality + maintenance read/patch
        finality_payload = {
            "status": "final",
            "writer": "daily-nav-job",
            "write_reason": "scheduled_close",
            "run_id": "run-parity-1",
            "nav_date": "2026-03-19",
        }
        nav_row = NAVHistory(
            date=date(2026, 3, 19),
            account="lx",
            total_value=100000.0,
            cash_value=20000.0,
            stock_value=80000.0,
            shares=100000.0,
            nav=1.0,
            stock_weight=0.8,
            cash_weight=0.2,
            cash_flow=5000.0,
            share_change=5000.0,
            pnl=1200.0,
            details={"finality": finality_payload, "run_id": "run-parity-1"},
        )
        backend.write_nav_record(nav_row, overwrite_existing=False, dry_run=False)
        with pytest.raises(ValueError, match="拒绝覆盖"):
            backend.write_nav_record(nav_row, overwrite_existing=False, dry_run=False)

        loaded_nav = backend.get_nav_on_date("lx", date(2026, 3, 19))
        assert loaded_nav is not None
        assert loaded_nav.details["finality"] == finality_payload
        assert backend.get_latest_nav("lx").date == date(2026, 3, 19)
        assert backend.get_total_shares("lx") == 100000.0

        maint_rows = backend.read_nav_maintenance_rows("lx")
        assert len(maint_rows) == 1
        assert maint_rows[0]["field_states"]["fund_value"]["state"] in {"null", "missing"}
        assert maint_rows[0]["field_states"]["details"]["value"]["finality"] == finality_payload

        # 4. Holdings snapshot upsert & fresh/raw_since reads
        snap = HoldingSnapshot(
            as_of="2026-03-19",
            account="lx",
            asset_id="CNY-CASH",
            broker="IBKR",
            quantity=1300.0,
            currency="CNY",
            price=1.0,
            cny_price=1.0,
            market_value_cny=1300.0,
            dedup_key="lx:2026-03-19:IBKR:CNY-CASH",
            asset_name="现金人民币",
        )
        snap_res = backend.batch_upsert_holding_snapshots([snap], dry_run=False)
        assert snap_res["created"] == 1
        fresh_snaps = backend.list_holding_snapshots_fresh(account="lx", as_of="2026-03-19")
        assert len(fresh_snaps) == 1 and fresh_snaps[0].market_value_cny == 1300.0
        raw_snaps = backend.list_holding_snapshots_raw_since(account="lx", start_as_of="2026-03-01")
        assert len(raw_snaps) == 1 and raw_snaps[0]["asset_id"] == "CNY-CASH"

        # 5. Transactions archive read-only tombstones
        tx = Transaction(
            tx_date=date(2026, 3, 19),
            tx_type=TransactionType.BUY,
            asset_id="AAPL",
            account="lx",
            quantity=1.0,
            price=180.0,
            currency="USD",
        )
        with pytest.raises(LegacyReadOnlyError):
            backend.add_transaction(tx)
        with pytest.raises(LegacyReadOnlyError):
            backend.delete_transaction_by_record_id("tx_1")

        # 6. Price cache & account source discovery
        backend.save_price(
            PriceCache(
                asset_id="AAPL",
                asset_name="Apple",
                asset_type=AssetType.US_STOCK,
                price=185.0,
                currency="USD",
                cny_price=1332.0,
            )
        )
        assert backend.get_price("AAPL").price == 185.0
        discovery = backend.list_account_sources()
        assert discovery.sources["holdings"] == ["lx"]
        assert discovery.sources["cash_flow"] == ["lx"]
        assert discovery.sources["nav_history"] == ["lx"]
        assert discovery.warnings == []

        # 7. Compensation mirror safe skip
        mirror_res = backend.mirror_compensation_task({"task_id": "repair_1", "status": "PENDING"})
        assert mirror_res["status"] == "skipped_unconfigured"


def test_accounts_groups_and_list_account_sources_excludes_empty_accounts(tmp_path):
    storage = _make_sqlite_storage(tmp_path)
    acc_active = storage.accounts.create_account(account_id="lx", display_name="LX 主户")
    acc_archived = storage.accounts.create_account(
        account_id="old_acc",
        display_name="归档户",
        status="archived",
        nav_enabled=False,
    )
    assert acc_active["status"] == "active"
    assert acc_archived["nav_enabled"] is False

    # Empty newly created accounts MUST NOT leak into list_account_sources()
    discovery = storage.list_account_sources()
    assert discovery.sources == {
        "holdings": [],
        "transactions": [],
        "cash_flow": [],
        "nav_history": [],
    }

    # Deadline exceeded raises TimeoutError
    with pytest.raises(TimeoutError):
        storage.list_account_sources(deadline=time.monotonic() - 1.0)

    # Groups reject archived accounts, deduplicate members preserving order, and never delete accounts
    with pytest.raises(ValueError, match="archived"):
        storage.groups.create_group(name="BadGroup", account_ids=["lx", "old_acc"])

    storage.accounts.create_account(account_id="sy", display_name="SY")
    grp = storage.groups.create_group(name="Family", account_ids=["sy", "lx", "sy"])
    assert grp["account_ids"] == ["sy", "lx"]
    assert storage.groups.delete_group(grp["group_id"]) is True
    assert storage.accounts.get_account("lx") is not None
    assert storage.accounts.get_account("sy") is not None


def test_nav_corrupt_details_json_fails_closed_no_silent_downgrade(tmp_path):
    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            "INSERT INTO nav_history(record_id, account, date, total_value, shares, nav, "
            "details_json, created_at_utc, updated_at_utc) "
            "VALUES ('nav_corrupt', 'lx', '2026-03-19', '100', '100', '1', '{bad-json', "
            "'2026-03-19T00:00:00Z', '2026-03-19T00:00:00Z')"
        )
    with pytest.raises(NavHistoryReadIntegrityError):
        storage.get_nav_history("lx")
    with pytest.raises(NavHistoryReadIntegrityError):
        storage.read_nav_maintenance_rows("lx")


def test_wide_cash_flow_manual_scope_finds_whitespace_and_fullwidth_brokers(tmp_path):
    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    with storage.connection_manager.write_transaction() as conn:
        for idx, broker in enumerate((" 富途 ", "\u3000富途\u3000", "\t富途\t"), start=1):
            conn.execute(
                "INSERT INTO cash_flow(record_id, flow_date, account, broker, amount, currency, "
                "created_at_utc, updated_at_utc) "
                "VALUES (?, '2026-04-01', 'lx', ?, '1000', 'CNY', "
                "'2026-04-01T00:00:00Z', '2026-04-01T00:00:00Z')",
                (f"cf_ws_{idx}", broker),
            )
    candidates = storage.cash_flow.list_manual_scope_candidates(
        account="lx",
        flow_date="2026-04-01",
        currency="CNY",
    )
    assert [c.record_id for c in candidates] == ["cf_ws_1", "cf_ws_2", "cf_ws_3"]
    assert all(c.source == "sqlite" for c in candidates)


def test_apply_cash_effect_atomic_update_insert_and_rollback_on_duplicate_futu_posting(tmp_path):
    storage = _make_sqlite_storage(tmp_path)
    existing = storage.holdings.create_holding_decimal(
        account="lx",
        broker="IBKR",
        asset_id="CNY-CASH",
        asset_name="CNY Cash",
        asset_type="cash",
        quantity=Decimal("100.00"),
        currency="CNY",
    )
    preview_hash = hashlib.sha256(b"p1").hexdigest()
    res = storage.holdings.apply_cash_effect_atomic(
        effect_id="cfe_1",
        effect_version=1,
        preview_hash=preview_hash,
        targets=[
            {
                "account": "lx",
                "broker": "IBKR",
                "asset_id": "CNY-CASH",
                "currency": "CNY",
                "quantity": Decimal("150.00"),
            },
            {
                "account": "lx",
                "broker": "雪盈",
                "asset_id": "CNY-CASH",
                "currency": "CNY",
                "quantity": Decimal("50.00"),
            },
        ],
        preconditions=[
            {"exists": True, "record_id": existing["record_id"], "row_version": 1},
            {"exists": False, "record_id": None, "row_version": None},
        ],
        futu_posting_account="lx",
        futu_posting_reference="FT-POST-1",
    )
    assert res["effect_id"] == "cfe_1"
    assert storage.holdings.get_holding_decimal_row(existing["record_id"])["row_version"] == 2
    assert storage.holdings.get_holding_decimal_row(existing["record_id"])["quantity"] == Decimal("150")
    inserted = storage.holdings.find_holding_decimal_row(
        account="lx", broker="雪盈", asset_id="CNY-CASH"
    )
    assert inserted is not None and inserted["quantity"] == Decimal("50") and inserted["row_version"] == 1
    assert storage.holdings.get_effect_apply_receipt("cfe_1")["futu_posting_reference"] == "FT-POST-1"

    # Duplicate futu_posting_reference rolls back CASH update atomically!
    before_seq = storage.get_write_seq()
    with pytest.raises(sqlite3.IntegrityError):
        storage.holdings.apply_cash_effect_atomic(
            effect_id="cfe_2",
            effect_version=1,
            preview_hash=preview_hash,
            targets=[
                {
                    "account": "lx",
                    "broker": "IBKR",
                    "asset_id": "CNY-CASH",
                    "currency": "CNY",
                    "quantity": Decimal("999.00"),
                }
            ],
            preconditions=[
                {"exists": True, "record_id": existing["record_id"], "row_version": 2}
            ],
            futu_posting_account="lx",
            futu_posting_reference="FT-POST-1",
        )
    assert storage.holdings.get_holding_decimal_row(existing["record_id"])["quantity"] == Decimal("150")
    assert storage.holdings.get_holding_decimal_row(existing["record_id"])["row_version"] == 2
    assert storage.get_write_seq() == before_seq


def test_fd_close_no_leak_nested_write_rejected_and_concurrent_writes(tmp_path):
    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")

    # Warm up once then measure FD count over 40 read/write cycles
    storage.get_holdings(account="lx")
    before_fds = _open_fd_count()
    for idx in range(40):
        storage.holdings.create_holding_decimal(
            account="lx",
            broker="IBKR",
            asset_id=f"STK{idx:03d}",
            asset_name=f"Stock {idx}",
            asset_type="us_stock",
            quantity=Decimal(idx + 1),
            currency="USD",
        )
        storage.get_holdings(account="lx")
    after_fds = _open_fd_count()
    if before_fds >= 0 and after_fds >= 0:
        assert after_fds - before_fds <= 4, f"FD leak detected: before={before_fds}, after={after_fds}"

    # Nested write transaction on same thread is rejected
    with storage.connection_manager.write_transaction():
        with pytest.raises(RuntimeError, match="nested SQLite write transactions"):
            with storage.connection_manager.write_transaction():
                pass

    # Lock order violation: upgrading LOCK_SH -> LOCK_EX in same thread is rejected
    with host_quiesce_shared(data_dir=tmp_path):
        with pytest.raises(RuntimeError, match="lock order violation"):
            with host_quiesce_exclusive(data_dir=tmp_path):
                pass

    # Multi-thread concurrent writes serialize cleanly without database-is-locked errors
    def _worker(i: int) -> int:
        row = storage.holdings.create_holding_decimal(
            account="lx",
            broker="ConcurrentBroker",
            asset_id=f"T{i:03d}",
            asset_name=f"Thread {i}",
            asset_type="us_stock",
            quantity=Decimal("1.5"),
            currency="USD",
        )
        return row["row_version"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        versions = list(pool.map(_worker, range(18)))
    assert versions == [1] * 18
    assert len(storage.holdings.list_holding_decimal_rows(account="lx", broker="ConcurrentBroker")) == 18


def test_config_doctor_sqlite_mode_validates_existing_and_corrupt_db(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.yaml"
    db_file = tmp_path / "portfolio.sqlite3"
    cfg_file.write_text(
        f"data:\n  dir: {tmp_path}\nstorage:\n  backend: sqlite\n  sqlite:\n    path: {db_file}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("PM_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("PM_SQLITE_DB_PATH", raising=False)
    monkeypatch.delenv("PM_FEISHU_NOTIFICATIONS_ENABLED", raising=False)
    monkeypatch.setattr(config, "_cached_config", None)

    # Before DB exists: valid config, and create_storage() refuses implicit DB creation
    res_pre = config.validate_deploy_config()
    assert res_pre["success"] is True
    assert res_pre["sqlite_db_exists"] is False
    with pytest.raises(RuntimeError, match="not initialized"):
        create_storage()
    assert not db_file.exists()

    # After explicit cold-start SQLite init: create_storage() succeeds and doctor sees v1/seq=0
    from src.storage.sqlite.backup import init_sqlite_storage

    init_sqlite_storage(cutover_date="2026-01-01", confirm=True)
    storage = create_storage()
    assert isinstance(storage, SqliteStorage)
    res_post = config.validate_deploy_config()
    assert res_post["success"] is True
    assert res_post["sqlite_db_exists"] is True
    assert res_post["sqlite_schema_version"] == 1
    assert res_post["sqlite_write_seq"] == 0

    # Corrupt DB fails closed
    db_file.write_bytes(b"not-a-sqlite-database")
    res_bad = config.validate_deploy_config()
    assert res_bad["success"] is False
    assert any(issue["key"] == "storage.sqlite.path" for issue in res_bad["issues"])


def test_cash_flow_effect_store_applying_redline_protects_all_kinds(tmp_path):
    from src.app.cash_flow_effect_store import (
        CashFlowEffectStore,
        EffectApplyingProtectedError,
        sha256_json,
    )

    store = CashFlowEffectStore.initialize(
        cutover_date="2026-01-01",
        db_path=tmp_path / "cash_flow_effects.sqlite3",
    )

    for idx, kind in enumerate(
        ("cash_flow", "cash_holding_external_change", "broker_cash_reconciliation")
    ):
        rec_id = (
            f"cf_apply_{idx}"
            if kind == "cash_flow"
            else (
                f"holding:CNY-CASH|lx|IBKR_{idx}"
                if kind == "cash_holding_external_change"
                else f"futu-reconciliation:CNY-CASH|lx|富途_{idx}"
            )
        )
        src1 = {
            "record_id": rec_id,
            "account": "lx",
            "broker": "IBKR",
            "currency": "CNY",
            "signed_amount": "100.00",
            "flow_date": "2026-05-01",
        }
        v1 = store.create_version(
            source=src1,
            source_hash=sha256_json(src1),
            state="previewed",
            mode="apply_delta",
            event_type="discovered",
            effect_kind=kind,
        )
        applying = store.update_effect(
            v1["effect_id"],
            state="applying",
            fields={
                "preview_hash": "a" * 64,
                "targets_json": [{"account": "lx", "quantity": "100.00"}],
            },
            event_type="applying",
            expected_states={"previewed"},
        )
        assert applying["state"] == "applying"

        # 1. create_version with new source_hash MUST NOT supersede applying
        src2 = {**src1, "signed_amount": "200.00"}
        with pytest.raises(EffectApplyingProtectedError) as exc_create:
            store.create_version(
                source=src2,
                source_hash=sha256_json(src2),
                state="pending",
                mode="apply_delta",
                event_type="source_changed",
                effect_kind=kind,
            )
        assert exc_create.value.code == "EFFECT_APPLYING_IN_PROGRESS"
        assert store.get_latest_for_record(rec_id, effect_kind=kind)["effect_id"] == v1["effect_id"]
        assert store.get_effect(v1["effect_id"])["state"] == "applying"

        # 2. update_effect without allow_applying_transition=True is blocked (both with and without expected_states)
        with pytest.raises(EffectApplyingProtectedError) as exc_upd1:
            store.update_effect(
                v1["effect_id"],
                state="record_only",
                fields={"targets_json": None, "preview_hash": None},
                event_type="auto_resolve",
            )
        assert exc_upd1.value.code == "EFFECT_APPLYING_IN_PROGRESS"

        with pytest.raises(EffectApplyingProtectedError) as exc_upd2:
            store.update_effect(
                v1["effect_id"],
                state="stale",
                event_type="stale",
                expected_states={"applying"},
            )
        assert exc_upd2.value.code == "EFFECT_APPLYING_IN_PROGRESS"

        still = store.get_effect(v1["effect_id"])
        assert still["state"] == "applying"
        assert still["preview_hash"] == "a" * 64
        assert still["targets"] == [{"account": "lx", "quantity": "100.00"}]

        # 3. Explicit allow_applying_transition=True succeeds cleanly
        done = store.update_effect(
            v1["effect_id"],
            state="applied",
            event_type="applied",
            expected_states={"applying"},
            allow_applying_transition=True,
        )
        assert done["state"] == "applied"


def test_finding_01_concurrent_create_version_cannot_supersede_applying_all_kinds(tmp_path, monkeypatch):
    """Finding 01: BEGIN IMMEDIATE + conditional update prevent create_version from overwriting applying."""
    import threading
    import uuid as uuid_mod
    from src.app.cash_flow_effect_store import (
        CashFlowEffectStore,
        EffectApplyingProtectedError,
        sha256_json,
    )

    db_path = tmp_path / "cash_flow_effects.sqlite3"
    store_a = CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db_path, data_dir=tmp_path)
    store_b = CashFlowEffectStore(db_path=db_path, data_dir=tmp_path)

    for kind, rec_id in (
        ("cash_flow", "cf_race_1"),
        ("cash_holding_external_change", "holding:CNY-CASH|lx|IBKR"),
        ("broker_cash_reconciliation", "futu-reconciliation:CNY-CASH|lx|富途证券"),
    ):
        src1 = {
            "record_id": rec_id,
            "account": "lx",
            "broker": "IBKR",
            "currency": "CNY",
            "signed_amount": "100.00",
            "flow_date": "2026-05-01",
        }
        v1 = store_a.create_version(
            source=src1,
            source_hash=sha256_json(src1),
            state="previewed",
            mode="apply_delta",
            effect_kind=kind,
        )
        store_a.update_effect(
            v1["effect_id"],
            state="previewed",
            fields={"preview_hash": "b" * 64, "targets_json": [{"account": "lx", "quantity": "100.00"}]},
            event_type="previewed",
        )

        # Interleave: Connection B starts BEGIN IMMEDIATE, transitions v1 to 'applying',
        # while Connection A simultaneously calls create_version with a new source_hash.
        # Because create_version acquires BEGIN IMMEDIATE before SELECT, A must wait until
        # B commits 'applying' and then fail closed with EffectApplyingProtectedError.
        b_in_tx = threading.Event()
        allow_b_commit = threading.Event()
        a_result: dict[str, Any] = {}

        def run_b():
            with store_b.transaction():
                store_b.update_effect(
                    v1["effect_id"],
                    state="applying",
                    event_type="apply_started",
                    expected_states={"previewed"},
                )
                b_in_tx.set()
                allow_b_commit.wait(timeout=5)

        def run_a():
            src2 = {**src1, "signed_amount": "250.00"}
            try:
                store_a.create_version(
                    source=src2,
                    source_hash=sha256_json(src2),
                    state="pending",
                    mode="apply_delta",
                    effect_kind=kind,
                    event_type="source_changed",
                )
                a_result["status"] = "unexpected_success"
            except EffectApplyingProtectedError as exc:
                a_result["status"] = "protected"
                a_result["code"] = exc.code

        tb = threading.Thread(target=run_b)
        tb.start()
        assert b_in_tx.wait(timeout=5)

        ta = threading.Thread(target=run_a)
        ta.start()
        import time

        time.sleep(0.05)
        allow_b_commit.set()
        tb.join(timeout=5)
        ta.join(timeout=5)

        assert a_result == {"status": "protected", "code": "EFFECT_APPLYING_IN_PROGRESS"}
        latest = store_a.get_latest_for_record(rec_id, effect_kind=kind)
        assert latest["effect_id"] == v1["effect_id"]
        assert latest["state"] == "applying"
        assert latest["targets"] == [{"account": "lx", "quantity": "100.00"}]
        events = store_a.list_events(v1["effect_id"])
        assert all(ev["event_type"] != "superseded" for ev in events)

        # Also verify reuse of an outer store.transaction() rejects applying cleanly
        with pytest.raises(EffectApplyingProtectedError):
            with store_a.transaction():
                src3 = {**src1, "signed_amount": "300.00"}
                store_a.create_version(
                    source=src3,
                    source_hash=sha256_json(src3),
                    state="pending",
                    mode="apply_delta",
                    effect_kind=kind,
                )

    # Also verify uuid.uuid4 interleaving cannot sneak in between SELECT and UPDATE
    # because BEGIN IMMEDIATE already holds the SQLite write lock across the entire method.
    src_u1 = {
        "record_id": "cf_uuid_race",
        "account": "lx",
        "broker": "IBKR",
        "currency": "CNY",
        "signed_amount": "10.00",
        "flow_date": "2026-05-02",
    }
    vu1 = store_a.create_version(source=src_u1, source_hash=sha256_json(src_u1), state="previewed", mode="apply_delta")
    orig_uuid4 = uuid_mod.uuid4
    interleave_attempted = {"blocked_or_waited": False}

    def hooked_uuid4():
        # While A is inside BEGIN IMMEDIATE, an immediate write from B cannot modify vu1
        conn_probe = sqlite3.connect(db_path, timeout=0.05)
        try:
            with pytest.raises(sqlite3.OperationalError):
                conn_probe.execute("BEGIN IMMEDIATE")
            interleave_attempted["blocked_or_waited"] = True
        finally:
            conn_probe.close()
        return orig_uuid4()

    monkeypatch.setattr(uuid_mod, "uuid4", hooked_uuid4)
    src_u2 = {**src_u1, "signed_amount": "20.00"}
    vu2 = store_a.create_version(source=src_u2, source_hash=sha256_json(src_u2), state="pending", mode="apply_delta")
    assert interleave_attempted["blocked_or_waited"] is True
    assert vu2["version"] == 2
    assert store_a.get_effect(vu1["effect_id"])["state"] == "superseded"


def test_finding_05_holding_increments_and_stale_tail_patch_preserve_decimal(tmp_path):
    """Finding 05: upsert_holding / upsert_holdings_bulk preserve 12-decimal tail; stale patches conflict."""
    storage = _make_sqlite_storage(tmp_path)
    created = storage.holdings.create_holding_decimal(
        account="lx",
        broker="IBKR",
        asset_id="PREC1",
        asset_name="High Precision Asset",
        asset_type="us_stock",
        quantity=Decimal("123456789012.123456789012"),
        currency="USD",
    )

    # Single protocol upsert_holding adds 1 without float truncation
    storage.upsert_holding(
        Holding(
            asset_id="PREC1",
            asset_name="High Precision Asset",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=1,
            currency="USD",
        )
    )
    row_after_single = storage.holdings.get_holding_decimal_row(created["record_id"])
    assert row_after_single["quantity_text"] == "123456789013.123456789012"

    # Bulk additive upsert_holdings_bulk adds 1 without float truncation
    storage.upsert_holdings_bulk(
        [
            Holding(
                asset_id="PREC1",
                asset_name="High Precision Asset",
                asset_type=AssetType.US_STOCK,
                account="lx",
                broker="IBKR",
                quantity=1,
                currency="USD",
            )
        ],
        mode="additive",
    )
    row_after_bulk = storage.holdings.get_holding_decimal_row(created["record_id"])
    assert row_after_bulk["quantity_text"] == "123456789014.123456789012"

    # Stale tail patch: read base, then mutate only the 12th fractional digit (...012 -> ...013)
    base = storage.get_holding_fresh("PREC1", "lx", "IBKR")
    assert base is not None
    stale_patch = HoldingPatch.from_base(base, quantity=100)
    storage.holdings.update_holding_decimal(
        created["record_id"],
        quantity=Decimal("123456789014.123456789013"),
    )
    with pytest.raises(HoldingMutationConflictError):
        storage.apply_holding_patch(stale_patch)
    assert (
        storage.holdings.get_holding_decimal_row(created["record_id"])["quantity_text"]
        == "123456789014.123456789013"
    )

    # Unversioned float-only base Holding cannot overwrite a lossy high-precision SQLite row
    manual_base = Holding(
        record_id=created["record_id"],
        asset_id="PREC1",
        asset_name="High Precision Asset",
        asset_type=AssetType.US_STOCK,
        account="lx",
        broker="IBKR",
        quantity=float(Decimal("123456789014.123456789013")),
        currency="USD",
        created_at=base.created_at,
        updated_at=storage.get_holding_fresh("PREC1", "lx", "IBKR").updated_at,
    )
    unversioned_patch = HoldingPatch.from_base(manual_base, quantity=100)
    with pytest.raises(HoldingMutationConflictError):
        storage.apply_holding_patch(unversioned_patch)


def test_finding_06_no_1e8_zero_tolerance_on_tiny_nonzero_holdings(tmp_path):
    """Finding 06: legal 12-decimal tiny holdings are never zeroed or deleted unless exact zero."""
    storage = _make_sqlite_storage(tmp_path)
    created = storage.holdings.create_holding_decimal(
        account="lx",
        broker="IBKR",
        asset_id="TINY1",
        asset_name="Tiny Stock",
        asset_type="us_stock",
        quantity=Decimal("0.000000000001"),
        currency="USD",
    )

    # Zero delta must preserve 0.000000000001 (never snap to 0)
    storage.update_holding_quantity("TINY1", "lx", 0, broker="IBKR")
    assert storage.holdings.get_holding_decimal_row(created["record_id"])["quantity"] == Decimal(
        "0.000000000001"
    )

    # delete_holding_if_zero must return False and preserve row
    assert storage.delete_holding_if_zero("TINY1", "lx", "IBKR") is False
    assert storage.holdings.get_holding_decimal_row(created["record_id"]) is not None

    # Overshooting negative delta must fail (no -1e-8 tolerance)
    with pytest.raises(ValueError, match="negative"):
        storage.update_holding_quantity("TINY1", "lx", Decimal("-0.000000000002"), broker="IBKR")

    # 13-decimal delta rejected BEFORE arithmetic with NumericDomainError
    with pytest.raises(NumericDomainError) as exc_scale:
        storage.update_holding_quantity("TINY1", "lx", Decimal("0.0000000000001"), broker="IBKR")
    assert exc_scale.value.status_code == 422

    # Exact subtraction to 0 succeeds, and THEN delete_holding_if_zero returns True
    storage.update_holding_quantity("TINY1", "lx", Decimal("-0.000000000001"), broker="IBKR")
    assert storage.holdings.get_holding_decimal_row(created["record_id"])["quantity"] == Decimal("0")
    assert storage.delete_holding_if_zero("TINY1", "lx", "IBKR") is True
    assert storage.holdings.get_holding_decimal_row(created["record_id"]) is None


def test_finding_08_reconcile_cash_flows_enforces_decimal_and_cny_bounds(tmp_path):
    """Finding 08: manual FX reconcile rejects >= 10^12 CNY with 422 and preserves FX tail digits."""
    from src.domain.cash_flow_contracts import expected_cash_flow_dedup_key_from_values

    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.cash_flow.add_cash_flow(
        CompletedCashFlowFacts.require(
            RawCashFlowRecord(
                record_id="cf_big_1",
                raw_fields={
                    "flow_date": date(2026, 5, 15),
                    "account": "lx",
                    "broker": "IBKR",
                    "amount": Decimal("140000000000.00"),
                    "currency": "USD",
                    "flow_type": "DEPOSIT",
                    "exchange_rate": Decimal("7"),
                    "cny_amount": Decimal("980000000000.00"),
                    "dedup_key": expected_cash_flow_dedup_key_from_values(
                        flow_date=date(2026, 5, 15),
                        account="lx",
                        broker="IBKR",
                        amount=Decimal("140000000000.00"),
                        currency="USD",
                        flow_type="DEPOSIT",
                    ),
                    "source": "manual",
                },
                source="test",
            )
        ),
        record_id="cf_big_1",
    )
    seq_before = storage.get_write_seq()

    # 140000000000 * 7.2 = 1008000000000 >= 10^12 -> 422 on both dry_run=True and dry_run=False
    for dry_run in (True, False):
        with pytest.raises(NumericDomainError) as exc_info:
            storage.reconcile_cash_flows(
                account="lx",
                record_id="cf_big_1",
                manual_exchange_rate=Decimal("7.2"),
                rate_date=date(2026, 5, 15),
                rate_source="bank-statement-2026-05-15",
                dry_run=dry_run,
            )
        assert exc_info.value.status_code == 422

    assert storage.get_write_seq() == seq_before
    with storage.connection_manager.read_connection() as conn:
        row = conn.execute("SELECT exchange_rate, cny_amount FROM cash_flow WHERE record_id = 'cf_big_1'").fetchone()
    assert row["exchange_rate"] == "7"
    assert row["cny_amount"] == "980000000000"

    # Below upper bound succeeds and preserves high-precision FX rate tail digits in TEXT
    storage.cash_flow.add_cash_flow(
        CompletedCashFlowFacts.require(
            RawCashFlowRecord(
                record_id="cf_fx_tail",
                raw_fields={
                    "flow_date": date(2026, 5, 16),
                    "account": "lx",
                    "broker": "IBKR",
                    "amount": Decimal("100.00"),
                    "currency": "USD",
                    "flow_type": "DEPOSIT",
                    "exchange_rate": Decimal("7"),
                    "cny_amount": Decimal("700.00"),
                    "dedup_key": expected_cash_flow_dedup_key_from_values(
                        flow_date=date(2026, 5, 16),
                        account="lx",
                        broker="IBKR",
                        amount=Decimal("100.00"),
                        currency="USD",
                        flow_type="DEPOSIT",
                    ),
                    "source": "manual",
                },
                source="test",
            )
        ),
        record_id="cf_fx_tail",
    )
    res = storage.reconcile_cash_flows(
        account="lx",
        record_id="cf_fx_tail",
        manual_exchange_rate=Decimal("7.123456789012345678"),
        rate_date=date(2026, 5, 16),
        rate_source="bank-statement-2026-05-16",
        dry_run=False,
    )
    assert res["success"] is True
    with storage.connection_manager.read_connection() as conn:
        tail_row = conn.execute(
            "SELECT exchange_rate, cny_amount FROM cash_flow WHERE record_id = 'cf_fx_tail'"
        ).fetchone()
    assert tail_row["exchange_rate"] == "7.123456789012345678"
    assert tail_row["cny_amount"] == "712.35"


def test_finding_15_apply_cash_effect_atomic_strict_preconditions_and_cash_only(tmp_path):
    """Finding 15: apply_cash_effect_atomic rejects missing preconditions and non-CASH targets."""
    storage = _make_sqlite_storage(tmp_path)
    stock = storage.holdings.create_holding_decimal(
        account="lx",
        broker="IBKR",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type="us_stock",
        quantity=Decimal("10"),
        currency="USD",
    )
    preview_hash = hashlib.sha256(b"p15").hexdigest()
    seq_before = storage.get_write_seq()

    # 1. Missing precondition fields ([{}]) rejected
    with pytest.raises(ValueError, match="precondition"):
        storage.holdings.apply_cash_effect_atomic(
            effect_id="cfe_bad_pre",
            effect_version=1,
            preview_hash=preview_hash,
            targets=[{
                "account": "lx",
                "broker": "IBKR",
                "asset_id": "USD-CASH",
                "currency": "USD",
                "quantity": Decimal("500.00"),
            }],
            preconditions=[{}],
        )
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="IBKR", asset_id="USD-CASH") is None
    assert storage.holdings.get_effect_apply_receipt("cfe_bad_pre") is None

    # 2. Targeting non-CASH holding (AAPL) even with valid record_id & row_version rejected
    with pytest.raises(ValueError, match="CASH"):
        storage.holdings.apply_cash_effect_atomic(
            effect_id="cfe_bad_aapl",
            effect_version=1,
            preview_hash=preview_hash,
            targets=[{
                "account": "lx",
                "broker": "IBKR",
                "asset_id": "AAPL",
                "currency": "USD",
                "quantity": Decimal("1000.00"),
            }],
            preconditions=[{"exists": True, "record_id": stock["record_id"], "row_version": 1}],
        )
    assert storage.holdings.get_holding_decimal_row(stock["record_id"])["quantity"] == Decimal("10")
    assert storage.holdings.get_effect_apply_receipt("cfe_bad_aapl") is None

    # 3. Currency mismatch on USD-CASH rejected
    with pytest.raises(ValueError, match="currency mismatch"):
        storage.holdings.apply_cash_effect_atomic(
            effect_id="cfe_bad_ccy",
            effect_version=1,
            preview_hash=preview_hash,
            targets=[{
                "account": "lx",
                "broker": "IBKR",
                "asset_id": "USD-CASH",
                "currency": "CNY",
                "quantity": Decimal("500.00"),
            }],
            preconditions=[{"exists": False, "record_id": None, "row_version": None}],
        )
    assert storage.get_write_seq() == seq_before


def test_finding_16_decimal_scale_independent_of_context_precision(tmp_path):
    """Finding 16: long-tail fractional values cannot bypass scale check via context rounding."""
    from decimal import localcontext
    from src.storage.sqlite.connection import (
        decimal_scale,
        validate_contract_multiplier,
        validate_holding_quantity,
    )

    long_tail = Decimal("1.00000000000000000000000000001")
    assert decimal_scale(long_tail) == 29
    with localcontext() as ctx:
        ctx.prec = 5
        assert decimal_scale(long_tail) == 29
        with pytest.raises(NumericDomainError) as exc_info:
            validate_holding_quantity(long_tail)
        assert exc_info.value.status_code == 422

    # Multiplier range check runs before int() conversion
    with pytest.raises(NumericDomainError) as exc_mult:
        validate_contract_multiplier(Decimal("1e1000000"))
    assert exc_mult.value.status_code == 422

    storage = _make_sqlite_storage(tmp_path)
    with pytest.raises(NumericDomainError):
        storage.holdings.create_holding_decimal(
            account="lx",
            broker="IBKR",
            asset_id="LONGTAIL",
            asset_name="Long Tail",
            asset_type="us_stock",
            quantity="1.00000000000000000000000000001",
            currency="USD",
        )


def test_finding_17_snapshots_and_repair_enforce_numeric_domains(tmp_path):
    """Finding 17: batch_upsert_holding_snapshots and patch_holding_record validate merged numeric domains."""
    from src.domain.holding_mutations import HoldingRepairPatch
    from src.domain.snapshot_contracts import snapshot_dedup_key
    from src.snapshot_models import HoldingSnapshot

    storage = _make_sqlite_storage(tmp_path)
    seq_before = storage.get_write_seq()

    # Snapshot price == 10^9 must fail with 422 NumericDomainError
    bad_snap = HoldingSnapshot(
        as_of="2026-05-15",
        account="lx",
        asset_id="AAPL",
        broker="IBKR",
        quantity=1,
        currency="CNY",
        price=10**9,
        cny_price=10**9,
        market_value_cny=10**9,
        dedup_key=snapshot_dedup_key(account="lx", as_of="2026-05-15", broker="IBKR", asset_id="AAPL"),
    )
    with pytest.raises(NumericDomainError) as exc_snap:
        storage.batch_upsert_holding_snapshots([bad_snap], dry_run=False)
    assert exc_snap.value.status_code == 422
    assert storage.get_write_seq() == seq_before
    assert storage.list_holding_snapshots_fresh(account="lx", as_of="2026-05-15") == []

    # Repair changing a 100.001 stock into asset_type='mmf' must fail with 422 CASH_PRECISION_EXCEEDED
    stock = storage.holdings.create_holding_decimal(
        account="lx",
        broker="IBKR",
        asset_id="FUNDX",
        asset_name="Fund X",
        asset_type="fund",
        quantity=Decimal("100.001"),
        currency="CNY",
    )
    seq_after_create = storage.get_write_seq()
    raw = storage.get_raw_holdings(record_id=stock["record_id"])[0]
    repair_patch = HoldingRepairPatch.from_raw(raw, {"asset_type": "mmf"})
    with pytest.raises(NumericDomainError) as exc_repair:
        storage.patch_holding_record(repair_patch)
    assert exc_repair.value.status_code == 422
    assert exc_repair.value.code == "CASH_PRECISION_EXCEEDED"
    assert storage.get_write_seq() == seq_after_create
    assert storage.holdings.get_holding_decimal_row(stock["record_id"])["asset_type"] == "fund"


def test_finding_18_native_holding_writes_validate_asset_class_and_industry(tmp_path):
    """Finding 18: invalid asset_class/industry are rejected on write so get_holdings never breaks."""
    storage = _make_sqlite_storage(tmp_path)
    with pytest.raises(ValueError, match="asset_class"):
        storage.holdings.create_holding_decimal(
            account="lx",
            broker="IBKR",
            asset_id="BADCLS",
            asset_name="Bad Class",
            asset_type="us_stock",
            quantity=Decimal("10"),
            currency="USD",
            asset_class="unknown",
        )
    with pytest.raises(ValueError, match="industry"):
        storage.holdings.create_holding_decimal(
            account="lx",
            broker="IBKR",
            asset_id="BADIND",
            asset_name="Bad Industry",
            asset_type="us_stock",
            quantity=Decimal("10"),
            currency="USD",
            industry="not-an-industry",
        )
    # Legal None and blank string accepted cleanly
    created = storage.holdings.create_holding_decimal(
        account="lx",
        broker="IBKR",
        asset_id="GOODCLS",
        asset_name="Good Class",
        asset_type="us_stock",
        quantity=Decimal("10"),
        currency="USD",
        asset_class="",
        industry=None,
    )
    assert created["asset_class"] is None
    assert created["industry"] is None
    with pytest.raises(ValueError, match="asset_class"):
        storage.holdings.update_holding_decimal(created["record_id"], asset_class="bogus")
    assert len(storage.get_holdings(account="lx")) == 1


def test_finding_19_ddl_rejects_tabs_newlines_and_fullwidth_whitespace(tmp_path):
    """Finding 19: DDL CHECK constraints reject tabs, newlines, NBSP, fullwidth space, and mixes."""
    storage = _make_sqlite_storage(tmp_path)
    ws_values = ["\t", "\n", "\r\n", "\u3000", "\u00a0", " \t\n\u3000 "]
    with storage.connection_manager.write_transaction() as conn:
        for bad in ws_values:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO effect_apply_receipts(
                        effect_id, effect_version, preview_hash, targets_applied_json,
                        futu_posting_account, futu_posting_reference, applied_at_utc
                    ) VALUES (?, 1, ?, '[]', NULL, NULL, '2026-01-01T00:00:00Z')
                    """,
                    (bad, "a" * 64),
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO effect_apply_receipts(
                        effect_id, effect_version, preview_hash, targets_applied_json,
                        futu_posting_account, futu_posting_reference, applied_at_utc
                    ) VALUES ('cfe_ws_test', 1, ?, '[]', ?, 'REF-1', '2026-01-01T00:00:00Z')
                    """,
                    ("a" * 64, bad),
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO effect_apply_receipts(
                        effect_id, effect_version, preview_hash, targets_applied_json,
                        futu_posting_account, futu_posting_reference, applied_at_utc
                    ) VALUES ('cfe_ws_test2', 1, ?, '[]', 'lx', ?, '2026-01-01T00:00:00Z')
                    """,
                    ("a" * 64, bad),
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO accounts(account_id, display_name, created_at_utc, updated_at_utc)
                    VALUES (?, 'Name', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                    """,
                    (bad,),
                )


def test_finding_20_upsert_holdings_bulk_reuses_preloaded_account_once(tmp_path, monkeypatch):
    """Finding 20: bulk inserting 20 holdings into an empty account reads the account only once."""
    storage = _make_sqlite_storage(tmp_path)
    orig_read = storage.holdings._raw_holdings_in_conn
    calls = {"count": 0}

    def counted_read(*args, **kwargs):
        calls["count"] += 1
        return orig_read(*args, **kwargs)

    monkeypatch.setattr(storage.holdings, "_raw_holdings_in_conn", counted_read)
    batch = [
        Holding(
            asset_id=f"STK{i:02d}",
            asset_name=f"Stock {i:02d}",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=10 + i,
            currency="USD",
        )
        for i in range(20)
    ]
    res = storage.upsert_holdings_bulk(batch, mode="additive")
    assert res["created"] == 20
    assert calls["count"] == 1


def test_finding_05_exact_holding_roundtrip_patch_additive_and_lossy_float_rejection(tmp_path):
    """Finding 05: replace_holding, upsert_holding, upsert_holdings_bulk, HoldingPatch preserve exact Decimals."""
    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="IBKR",
        asset_id="HI_PREC",
        asset_name="High Precision",
        asset_type="us_stock",
        quantity="123456789012.123456789012",
        avg_cost="10.12345678",
        currency="USD",
    )

    def _raw_qty_cost() -> tuple[str, str]:
        with storage.connection_manager.read_connection() as conn:
            row = conn.execute(
                "SELECT quantity, avg_cost FROM holdings WHERE asset_id = 'HI_PREC'"
            ).fetchone()
            return str(row["quantity"]), str(row["avg_cost"])

    # 1. Round-trip replace_holding(get_holding_fresh) preserves exact 12dp quantity and 8dp avg_cost
    fresh = storage.get_holding_fresh("HI_PREC", account="lx", broker="IBKR")
    assert fresh is not None
    assert fresh.exact_quantity == Decimal("123456789012.123456789012")
    assert fresh.exact_avg_cost == Decimal("10.12345678")
    storage.replace_holding(fresh)
    assert _raw_qty_cost() == ("123456789012.123456789012", "10.12345678")

    # 2. HoldingPatch with Decimal tail update (012 -> 013) preserves exact 12th digit & untouched 8dp avg_cost
    fresh2 = storage.get_holding_fresh("HI_PREC", account="lx", broker="IBKR")
    patch_qty = HoldingPatch.from_base(fresh2, quantity=Decimal("123456789012.123456789013"))
    storage.apply_holding_patch(patch_qty)
    assert _raw_qty_cost() == ("123456789012.123456789013", "10.12345678")

    # 3. HoldingPatch updating avg_cost to another 8dp Decimal preserves exact avg_cost & untouched quantity
    fresh3 = storage.get_holding_fresh("HI_PREC", account="lx", broker="IBKR")
    patch_cost = HoldingPatch.from_base(fresh3, avg_cost=Decimal("10.12345679"))
    storage.apply_holding_patch(patch_cost)
    assert _raw_qty_cost() == ("123456789012.123456789013", "10.12345679")

    # Reset back to exact 012 / 10.12345678 via HoldingPatch
    fresh4 = storage.get_holding_fresh("HI_PREC", account="lx", broker="IBKR")
    storage.apply_holding_patch(
        HoldingPatch.from_base(
            fresh4,
            quantity=Decimal("123456789012.123456789012"),
            avg_cost=Decimal("10.12345678"),
        )
    )
    assert _raw_qty_cost() == ("123456789012.123456789012", "10.12345678")

    # 4. Lossy float projections (model_dump roundtrip) MUST be rejected on replace, bulk replace, and patch
    fresh5 = storage.get_holding_fresh("HI_PREC", account="lx", broker="IBKR")
    lossy_holding = Holding(**fresh5.model_dump())
    seq_before_lossy = storage.get_write_seq()
    with pytest.raises(HoldingMutationConflictError, match="lossy float"):
        storage.replace_holding(lossy_holding)
    with pytest.raises(HoldingMutationConflictError, match="lossy float"):
        storage.upsert_holdings_bulk([lossy_holding], mode="replace")
    with pytest.raises(HoldingMutationConflictError, match="lossy float"):
        storage.apply_holding_patch(HoldingPatch.from_base(fresh5, quantity=float(fresh5.quantity)))
    with pytest.raises(HoldingMutationConflictError, match="lossy float"):
        storage.apply_holding_patch(HoldingPatch.from_base(fresh5, avg_cost=float(fresh5.avg_cost)))
    assert storage.get_write_seq() == seq_before_lossy
    assert _raw_qty_cost() == ("123456789012.123456789012", "10.12345678")

    # 5. Bulk replace with exact holding preserves exact values
    storage.upsert_holdings_bulk([fresh5], mode="replace")
    assert _raw_qty_cost() == ("123456789012.123456789012", "10.12345678")

    # 6. Single-row additive upsert with two exact high-precision operands yields exact sum
    fresh6 = storage.get_holding_fresh("HI_PREC", account="lx", broker="IBKR")
    storage.upsert_holding(fresh6)
    assert _raw_qty_cost() == ("246913578024.246913578024", "10.12345678")

    # 7. Bulk additive upsert with exact high-precision operand also yields exact sum
    storage.upsert_holdings_bulk([fresh6], mode="additive")
    assert _raw_qty_cost() == ("370370367036.370370367036", "10.12345678")


def test_finding_17_snapshot_validates_raw_domain_before_rounding_and_preserves_8dp_avg_cost(tmp_path):
    """Finding 17: >12dp quantity rejected before rounding (zero write_seq change); 8dp avg_cost round-trips."""
    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")

    # 1. 13dp quantity MUST be rejected on create with write_seq unchanged
    seq_0 = storage.get_write_seq()
    bad_create = HoldingSnapshot(
        as_of="2026-06-25",
        account="lx",
        asset_id="AAPL",
        broker="IBKR",
        quantity=Decimal("1.0000000000001"),
        currency="USD",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("1.00"),
        dedup_key="lx:2026-06-25:IBKR:AAPL",
    )
    with pytest.raises(NumericDomainError) as exc_create:
        storage.batch_upsert_holding_snapshots([bad_create], dry_run=False)
    assert exc_create.value.code == "NUMERIC_PRECISION_EXCEEDED"
    assert storage.get_write_seq() == seq_0
    assert storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-25") == []

    # 2. Valid 8dp avg_cost persists verbatim and round-trips through fresh read
    good_snap = HoldingSnapshot(
        as_of="2026-06-25",
        account="lx",
        asset_id="AAPL",
        broker="IBKR",
        quantity=Decimal("1"),
        currency="USD",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("1.00"),
        avg_cost=Decimal("10.12345678"),
        dedup_key="lx:2026-06-25:IBKR:AAPL",
    )
    res = storage.batch_upsert_holding_snapshots([good_snap], dry_run=False)
    assert res["created"] == 1
    with storage.connection_manager.read_connection() as conn:
        row = conn.execute(
            "SELECT avg_cost FROM holdings_snapshot WHERE account = 'lx' AND as_of = '2026-06-25'"
        ).fetchone()
    assert row["avg_cost"] == "10.12345678"
    fresh = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-25")
    assert len(fresh) == 1
    assert fresh[0].exact_avg_cost == Decimal("10.12345678")

    # 3. 13dp quantity and 9dp avg_cost MUST be rejected on update with write_seq unchanged
    seq_1 = storage.get_write_seq()
    with pytest.raises(NumericDomainError) as exc_upd_qty:
        storage.batch_upsert_holding_snapshots([bad_create], dry_run=False)
    assert exc_upd_qty.value.code == "NUMERIC_PRECISION_EXCEEDED"
    bad_cost = HoldingSnapshot(
        as_of="2026-06-25",
        account="lx",
        asset_id="AAPL",
        broker="IBKR",
        quantity=Decimal("1"),
        currency="USD",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("1.00"),
        avg_cost=Decimal("10.123456789"),
        dedup_key="lx:2026-06-25:IBKR:AAPL",
    )
    with pytest.raises(NumericDomainError) as exc_upd_cost:
        storage.batch_upsert_holding_snapshots([bad_cost], dry_run=False)
    assert exc_upd_cost.value.code == "NUMERIC_PRECISION_EXCEEDED"
    assert storage.get_write_seq() == seq_1


def test_finding_26_feishu_holding_and_snapshot_cost_precision_consistency(tmp_path):
    """Finding 26: Feishu holdings & snapshots use unified 2dp avg_cost before planning/proving; SQLite keeps 8dp."""
    from datetime import UTC, datetime
    from unittest.mock import MagicMock
    from src.app.holdings_nav_preflight_service import ValidatedHoldingsSnapshot
    from src.app.holdings_reconciliation_service import HoldingsReconciliationEvaluation
    from src.app.holdings_validation import HoldingsValidator
    from src.app.snapshot_service import SnapshotService
    from src.app.valuation_service import ValuationService
    from src.domain.holding_mutations import (
        HoldingMutationProofError,
        HoldingPatch,
        HoldingTarget,
    )
    from src.domain.snapshot_contracts import (
        SnapshotSetActions,
        SnapshotSetConflictError,
        SnapshotWriteAuthority,
        snapshot_digest,
    )

    # --- Group 1: Feishu holdings upsert / patch / bulk / unprojected-target / drift ---
    client = _InMemoryFeishuClient()
    feishu = FeishuStorage(client=client)

    created = feishu.upsert_holding(
        Holding(
            asset_id="AAPL",
            asset_name="Apple",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=10,
            avg_cost=1.2345,
            currency="USD",
        )
    )
    assert created.avg_cost == 1.23
    assert created.exact_avg_cost == Decimal("1.23")
    assert created.quantity == 10.0

    # Retrying/adding quantity on the existing row succeeds cleanly
    added = feishu.upsert_holding(
        Holding(
            asset_id="AAPL",
            asset_name="Apple",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=5,
            avg_cost=1.2345,
            currency="USD",
        )
    )
    assert added.quantity == 15.0
    assert added.avg_cost == 1.23

    # apply_holding_patch with >2dp avg_cost projects to 2dp before writing & proving
    patched = feishu.apply_holding_patch(HoldingPatch.from_base(added, avg_cost=2.3456))
    assert patched.avg_cost == 2.35
    assert patched.exact_avg_cost == Decimal("2.35")

    # upsert_holdings_bulk create & replace with >2dp avg_cost succeed & prove readback
    bulk_create = feishu.upsert_holdings_bulk(
        [
            Holding(
                asset_id="MSFT",
                asset_name="Microsoft",
                asset_type=AssetType.US_STOCK,
                account="lx",
                broker="IBKR",
                quantity=4,
                avg_cost=3.4567,
                currency="USD",
            )
        ],
        mode="additive",
    )
    assert bulk_create["created"] == 1
    msft = feishu.get_holding_fresh("MSFT", "lx", "IBKR")
    assert msft is not None and msft.avg_cost == 3.46 and msft.exact_avg_cost == Decimal("3.46")

    bulk_replace = feishu.upsert_holdings_bulk(
        [
            Holding(
                asset_id="MSFT",
                asset_name="Microsoft",
                asset_type=AssetType.US_STOCK,
                account="lx",
                broker="IBKR",
                quantity=4,
                avg_cost=4.5678,
                currency="USD",
            )
        ],
        mode="replace",
    )
    assert bulk_replace["updated"] == 1
    msft2 = feishu.get_holding_fresh("MSFT", "lx", "IBKR")
    assert msft2 is not None and msft2.avg_cost == 4.57 and msft2.exact_avg_cost == Decimal("4.57")

    # Direct pre-built unprojected HoldingTarget fails closed BEFORE any remote write
    count_before = len(client.list_records("holdings"))
    unprojected_target = HoldingTarget.from_holdings(
        base=None,
        target=Holding(
            asset_id="NVDA",
            asset_name="NVIDIA",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=1,
            avg_cost=Decimal("1.2345"),
            currency="USD",
        ),
        owned_fields={"asset_name", "asset_type", "quantity", "currency", "avg_cost"},
    )
    with pytest.raises(ValueError, match="2-decimal persistence precision"):
        feishu.replace_holding(unprojected_target)
    assert len(client.list_records("holdings")) == count_before

    # Drift detection MUST remain strict (e.g. remote returns 1.24 instead of 1.23)
    orig_create = client.create_record

    def _drift_create(table_name: str, fields: dict):
        drifted = dict(fields)
        if table_name == "holdings" and drifted.get("asset_id") == "DRIFT":
            drifted["avg_cost"] = 1.24
        return orig_create(table_name, drifted)

    client.create_record = _drift_create  # type: ignore[method-assign]
    try:
        with pytest.raises(HoldingMutationProofError):
            feishu.upsert_holding(
                Holding(
                    asset_id="DRIFT",
                    asset_name="Drift Corp",
                    asset_type=AssetType.US_STOCK,
                    account="lx",
                    broker="IBKR",
                    quantity=1,
                    avg_cost=1.2345,
                    currency="USD",
                )
            )
    finally:
        client.create_record = orig_create  # type: ignore[method-assign]

    # --- Group 2: Feishu raw holding (avg_cost=1.2345) -> Validator -> Valuation -> SnapshotService ---
    snap_client = _InMemoryFeishuClient()
    snap_client.create_record(
        "holdings",
        {
            "asset_id": "000001.OF",
            "asset_name": "华夏成长",
            "asset_type": "otc_fund",
            "account": "lx",
            "broker": "天天基金",
            "quantity": 10,
            "avg_cost": 1.2345,
            "currency": "CNY",
            "asset_class": "中国资产",
            "industry": "其他",
        },
    )
    snap_feishu = FeishuStorage(client=snap_client)

    raw_rows = snap_feishu.get_raw_holdings(account="lx")
    validator = HoldingsValidator()
    report = validator.validate(raw_rows)
    assert report.blocking_count == 0
    evaluation = HoldingsReconciliationEvaluation(
        report=report,
        account="lx",
        record_id=None,
        evidence_by_account={},
    )
    frozen = ValidatedHoldingsSnapshot.from_evaluation(
        account="lx",
        records=raw_rows,
        evaluation=evaluation,
        source_fetch_time=datetime(2026, 6, 25, 8, 30, tzinfo=UTC),
        source_mode="feishu",
    )

    price_fetcher = MagicMock()
    price_snapshot = {
        "000001.OF": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "mock"}
    }
    valuation_svc = ValuationService(
        manager=MagicMock(),
        storage=snap_feishu,
        price_fetcher=price_fetcher,
    )
    normalized = valuation_svc.calculate_normalized_valuation(
        account="lx",
        holdings=frozen.to_valuation_holdings(),
        price_snapshot=price_snapshot,
        fetch_prices=False,
    )

    as_of = "2026-06-25"
    snap_svc = SnapshotService(storage=snap_feishu, data_dir=tmp_path / "feishu_snap_data")
    plan = snap_svc.plan_exact_set(
        account="lx",
        as_of=as_of,
        normalized_valuation=normalized,
    )
    assert len(plan.desired) == 1
    assert plan.desired[0].avg_cost == 1.23
    assert plan.desired[0].exact_avg_cost == Decimal("1.23")

    authority = SnapshotWriteAuthority(
        account="lx",
        as_of=as_of,
        run_id="run-26",
        issuer="test",
        overwrite_existing=False,
        confirmed=True,
        target_digest=normalized.target_digest(as_of=as_of),
    )
    bound = snap_svc.bind_authority(authority=authority, plan=plan, dry_run=False)
    apply_res = snap_svc.apply_exact_set(plan=plan, authority=bound, dry_run=False)
    assert apply_res["verified"] is True
    assert apply_res["created"] == 1

    readback = snap_feishu.list_holding_snapshots_fresh(account="lx", as_of=as_of)
    assert len(readback) == 1
    assert readback[0].avg_cost == 1.23
    assert readback[0].exact_avg_cost == Decimal("1.23")
    assert snapshot_digest(readback) == plan.row_digest

    # Idempotent retry against the same bound plan MUST succeed with zero mutations
    assert plan.residual_actions(readback).mutation_count == 0
    retry_res = snap_svc.apply_exact_set(plan=plan, authority=bound, dry_run=False)
    assert retry_res["verified"] is True
    assert retry_res["created"] == 0
    assert retry_res["updated"] == 0
    assert retry_res["unchanged"] == 1

    # Compatibility batch_upsert_holding_snapshots on Feishu is also idempotent for >2dp avg_cost
    unproj_snap = HoldingSnapshot(
        as_of=as_of,
        account="lx",
        asset_id="000001.OF",
        broker="天天基金",
        quantity=Decimal("10"),
        currency="CNY",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("10.00"),
        dedup_key=f"lx:{as_of}:天天基金:000001.OF",
        asset_name="华夏成长",
        avg_cost=Decimal("1.2345"),
        source="record_nav",
    )
    batch_retry = snap_feishu.batch_upsert_holding_snapshots([unproj_snap], dry_run=False)
    assert batch_retry["created"] == 0
    assert batch_retry["updated"] == 0
    assert batch_retry["unchanged"] == 1

    # Direct unprojected apply_holding_snapshot_actions fails closed BEFORE writing
    snap_count_before = len(snap_client.list_records("holdings_snapshot"))
    with pytest.raises(ValueError, match="2-decimal persistence precision"):
        snap_feishu.apply_holding_snapshot_actions(
            actions=SnapshotSetActions(creates=(unproj_snap,), updates=(), deletes=(), unchanged=0),
            current=(),
            dry_run=False,
        )
    assert len(snap_client.list_records("holdings_snapshot")) == snap_count_before

    # Remote snapshot drift (1.23 -> 1.24) MUST still be rejected by _assert_exact_readback
    snap_recs = snap_client.list_records("holdings_snapshot")
    snap_client.update_record("holdings_snapshot", snap_recs[0]["record_id"], {"avg_cost": 1.24})
    with pytest.raises(SnapshotSetConflictError):
        snap_svc.apply_exact_set(plan=plan, authority=bound, dry_run=False)

    # SQLite backend MUST retain full 8dp avg_cost through the exact same SnapshotService flow
    sqlite_storage = _make_sqlite_storage(tmp_path / "sqlite_26")
    sqlite_storage.accounts.create_account(account_id="lx", display_name="LX")
    sqlite_storage.upsert_holding(
        Holding(
            asset_id="000001.OF",
            asset_name="华夏成长",
            asset_type=AssetType.OTC_FUND,
            account="lx",
            broker="天天基金",
            quantity=Decimal("10"),
            avg_cost=Decimal("1.23456789"),
            currency="CNY",
            asset_class=AssetClass.CN_ASSET,
        )
    )
    sql_raw = sqlite_storage.get_raw_holdings(account="lx")
    sql_report = validator.validate(sql_raw)
    assert sql_report.blocking_count == 0
    sql_eval = HoldingsReconciliationEvaluation(
        report=sql_report,
        account="lx",
        record_id=None,
        evidence_by_account={},
    )
    sql_frozen = ValidatedHoldingsSnapshot.from_evaluation(
        account="lx",
        records=sql_raw,
        evaluation=sql_eval,
        source_fetch_time=datetime(2026, 6, 25, 8, 30, tzinfo=UTC),
        source_mode="sqlite",
    )
    sql_val = ValuationService(
        manager=MagicMock(),
        storage=sqlite_storage,
        price_fetcher=price_fetcher,
    ).calculate_normalized_valuation(
        account="lx",
        holdings=sql_frozen.to_valuation_holdings(),
        price_snapshot=price_snapshot,
        fetch_prices=False,
    )
    sql_snap_svc = SnapshotService(storage=sqlite_storage, data_dir=tmp_path / "sqlite_snap_data")
    sql_plan = sql_snap_svc.plan_exact_set(account="lx", as_of=as_of, normalized_valuation=sql_val)
    assert sql_plan.desired[0].exact_avg_cost == Decimal("1.23456789")
    sql_auth = SnapshotWriteAuthority(
        account="lx",
        as_of=as_of,
        run_id="run-26-sql",
        issuer="test",
        overwrite_existing=False,
        confirmed=True,
        target_digest=sql_val.target_digest(as_of=as_of),
    )
    sql_bound = sql_snap_svc.bind_authority(authority=sql_auth, plan=sql_plan, dry_run=False)
    sql_res = sql_snap_svc.apply_exact_set(plan=sql_plan, authority=sql_bound, dry_run=False)
    assert sql_res["verified"] is True
    sql_readback = sqlite_storage.list_holding_snapshots_fresh(account="lx", as_of=as_of)
    assert sql_readback[0].exact_avg_cost == Decimal("1.23456789")


def test_finding_27_sqlite_cash_additive_rejects_excess_precision_operands(tmp_path):
    """Finding 27: additive cash upserts validate each operand against 2dp cash domain; no silent rounding."""
    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")

    storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=Decimal("10"),
            currency="CNY",
        )
    )
    seq_base = storage.get_write_seq()

    def _cash(qty: Decimal) -> Holding:
        return Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=qty,
            currency="CNY",
        )

    # 1. Single upsert_holding rejects +0.005 and -0.005
    for bad_delta in (Decimal("0.005"), Decimal("-0.005")):
        with pytest.raises(NumericDomainError) as exc:
            storage.upsert_holding(_cash(bad_delta))
        assert exc.value.code == "CASH_PRECISION_EXCEEDED"
        assert storage.get_write_seq() == seq_base
        fresh = storage.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR")
        assert fresh is not None and fresh.exact_quantity == Decimal("10")

    # 2. Bulk additive rejects +0.005 and -0.005
    for bad_delta in (Decimal("0.005"), Decimal("-0.005")):
        with pytest.raises(NumericDomainError) as exc:
            storage.upsert_holdings_bulk([_cash(bad_delta)], mode="additive")
        assert exc.value.code == "CASH_PRECISION_EXCEEDED"
        assert storage.get_write_seq() == seq_base
        fresh = storage.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR")
        assert fresh is not None and fresh.exact_quantity == Decimal("10")

    # 3. Same-identity cancelling half-cents within one bulk additive batch MUST still be rejected
    with pytest.raises(NumericDomainError) as exc_cancel:
        storage.upsert_holdings_bulk(
            [_cash(Decimal("0.005")), _cash(Decimal("-0.005"))],
            mode="additive",
        )
    assert exc_cancel.value.code == "CASH_PRECISION_EXCEEDED"
    assert storage.get_write_seq() == seq_base

    # 4. Mixed batch with valid stock + invalid cash rolls back the entire transaction atomically
    valid_stock = Holding(
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        account="lx",
        broker="IBKR",
        quantity=Decimal("1"),
        currency="USD",
    )
    with pytest.raises(NumericDomainError) as exc_mixed:
        storage.upsert_holdings_bulk([valid_stock, _cash(Decimal("0.005"))], mode="additive")
    assert exc_mixed.value.code == "CASH_PRECISION_EXCEEDED"
    assert storage.get_write_seq() == seq_base
    assert storage.get_holding_fresh("AAPL", account="lx", broker="IBKR") is None
    fresh_cash = storage.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR")
    assert fresh_cash is not None and fresh_cash.exact_quantity == Decimal("10")

    # 5. Valid 2dp cash increments/decrements succeed cleanly
    res_add = storage.upsert_holding(_cash(Decimal("0.01")))
    assert res_add.exact_quantity == Decimal("10.01")
    res_bulk = storage.upsert_holdings_bulk([_cash(Decimal("-0.01"))], mode="additive")
    assert res_bulk["updated"] == 1
    final_cash = storage.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR")
    assert final_cash is not None and final_cash.exact_quantity == Decimal("10")


def test_finding_28_holding_snapshot_model_copy_syncs_exact_fields(tmp_path):
    """Finding 28: HoldingSnapshot.model_copy(update=...) syncs _exact_* attrs, enforces replay check, and preserves untouched tails."""
    from pydantic import ValidationError

    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")

    seed = HoldingSnapshot(
        as_of="2026-06-25",
        account="lx",
        asset_id="AAPL",
        broker="IBKR",
        quantity=Decimal("1"),
        currency="USD",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("1.00"),
        avg_cost=Decimal("10"),
        dedup_key="lx:2026-06-25:IBKR:AAPL",
    )
    assert storage.batch_upsert_holding_snapshots([seed], dry_run=False)["created"] == 1
    base = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-25")[0]

    # 1. Update avg_cost to 11.0 via model_copy
    upd_cost = base.model_copy(update={"avg_cost": 11.0})
    assert upd_cost.exact_avg_cost == Decimal("11.0")
    res1 = storage.batch_upsert_holding_snapshots([upd_cost], dry_run=False)
    assert res1["updated"] == 1 and res1["unchanged"] == 0
    fresh1 = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-25")[0]
    assert fresh1.exact_avg_cost == Decimal("11")

    # 2. Clear avg_cost to None via model_copy
    clr_cost = fresh1.model_copy(update={"avg_cost": None})
    assert clr_cost.avg_cost is None and clr_cost.exact_avg_cost is None
    res2 = storage.batch_upsert_holding_snapshots([clr_cost], dry_run=False)
    assert res2["updated"] == 1 and res2["unchanged"] == 0
    fresh2 = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-25")[0]
    assert fresh2.avg_cost is None and fresh2.exact_avg_cost is None

    # 3. Linked quantity + market_value_cny update via model_copy
    upd_qty_mv = fresh2.model_copy(update={"quantity": 2.0, "market_value_cny": 2.0})
    assert upd_qty_mv.exact_quantity == Decimal("2.0")
    assert upd_qty_mv.exact_market_value_cny == Decimal("2.0")
    res3 = storage.batch_upsert_holding_snapshots([upd_qty_mv], dry_run=False)
    assert res3["updated"] == 1 and res3["unchanged"] == 0
    fresh3 = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-25")[0]
    assert fresh3.exact_quantity == Decimal("2") and fresh3.exact_market_value_cny == Decimal("2")

    # 4. Unlinked quantity update without matching market_value_cny MUST raise ValidationError
    with pytest.raises(ValidationError, match="market_value_cny replay mismatch"):
        fresh3.model_copy(update={"quantity": 3.0})

    # 5. Untouched high-precision tail digits survive both numeric and metadata model_copy
    hi_snap = HoldingSnapshot(
        as_of="2026-06-26",
        account="lx",
        asset_id="AAPL",
        broker="IBKR",
        quantity=Decimal("1.000000000001"),
        currency="USD",
        price=Decimal("10"),
        cny_price=Decimal("10"),
        market_value_cny=Decimal("10.00"),
        avg_cost=Decimal("5.12345678"),
        dedup_key="lx:2026-06-26:IBKR:AAPL",
    )
    assert storage.batch_upsert_holding_snapshots([hi_snap], dry_run=False)["created"] == 1
    hi_fresh = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-26")[0]

    meta_copy = hi_fresh.model_copy(update={"record_id": "rec-meta", "remark": "copied"})
    assert meta_copy.record_id == "rec-meta"
    assert meta_copy.exact_quantity == Decimal("1.000000000001")
    assert meta_copy.exact_avg_cost == Decimal("5.12345678")

    cost_copy = hi_fresh.model_copy(update={"avg_cost": Decimal("6.87654321")})
    assert cost_copy.exact_quantity == Decimal("1.000000000001")
    assert cost_copy.exact_avg_cost == Decimal("6.87654321")
    assert storage.batch_upsert_holding_snapshots([cost_copy], dry_run=False)["updated"] == 1
    hi_after = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-26")[0]
    assert hi_after.exact_quantity == Decimal("1.000000000001")
    assert hi_after.exact_avg_cost == Decimal("6.87654321")

    # 6. Illegal precision introduced via model_copy MUST be rejected with zero writes
    seq_before_bad = storage.get_write_seq()
    bad_copy = hi_after.model_copy(update={"avg_cost": Decimal("1.123456789")})
    assert bad_copy.exact_avg_cost == Decimal("1.123456789")
    with pytest.raises(NumericDomainError) as exc_bad:
        storage.batch_upsert_holding_snapshots([bad_copy], dry_run=False)
    assert exc_bad.value.code == "NUMERIC_PRECISION_EXCEEDED"
    assert storage.get_write_seq() == seq_before_bad
    hi_unchanged = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-26")[0]
    assert hi_unchanged.exact_avg_cost == Decimal("6.87654321")


def test_finding_29_feishu_quantity_precision_rejects_lossy_and_preserves_sqlite(tmp_path):
    """Finding 29: Feishu rejects quantities that cannot round-trip via float before writing; SQLite stays exact."""
    from src.domain.holding_mutations import (
        HoldingMutationProofError,
        HoldingPatch,
        HoldingTarget,
    )

    lossy_qty = Decimal("12345.123456789123")
    assert Decimal(str(float(lossy_qty))) != lossy_qty

    client = _InMemoryFeishuClient()
    feishu = FeishuStorage(client=client)

    # 1. Single upsert_holding with lossy Decimal quantity fails BEFORE any remote write;
    #    retrying the exact same call also fails with zero writes (never silently adds twice).
    lossy_holding = Holding(
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        account="lx",
        broker="IBKR",
        quantity=lossy_qty,
        avg_cost=1.2345,
        currency="USD",
    )
    for _attempt in range(2):
        with pytest.raises(ValueError, match="cannot round-trip losslessly"):
            feishu.upsert_holding(lossy_holding)
        assert client.list_records("holdings") == []

    # 2. Seed a lossless holding, then verify patch / replace / additive upsert reject lossy quantity with zero writes
    seeded = feishu.upsert_holding(
        Holding(
            asset_id="AAPL",
            asset_name="Apple",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=Decimal("10.25"),
            avg_cost=1.2345,
            currency="USD",
        )
    )
    assert seeded.quantity == 10.25
    assert seeded.exact_quantity == Decimal("10.25")
    assert seeded.avg_cost == 1.23

    with pytest.raises(ValueError, match="cannot round-trip losslessly"):
        feishu.apply_holding_patch(HoldingPatch.from_base(seeded, quantity=lossy_qty))
    with pytest.raises(ValueError, match="cannot round-trip losslessly"):
        feishu.replace_holding(
            Holding(
                asset_id="AAPL",
                asset_name="Apple",
                asset_type=AssetType.US_STOCK,
                account="lx",
                broker="IBKR",
                quantity=lossy_qty,
                avg_cost=1.23,
                currency="USD",
            )
        )
    with pytest.raises(ValueError, match="cannot round-trip losslessly"):
        feishu.replace_holding(
            HoldingTarget.from_holdings(
                base=seeded,
                target=seeded.model_copy(update={"quantity": lossy_qty}),
                owned_fields={"quantity"},
            )
        )
    with pytest.raises(ValueError, match="cannot round-trip losslessly"):
        feishu.upsert_holding(lossy_holding)
    unchanged = feishu.get_holding_fresh("AAPL", "lx", "IBKR")
    assert unchanged is not None and unchanged.exact_quantity == Decimal("10.25")

    # 3. Bulk mixed batch (1 valid new row + 1 lossy row) MUST fail BEFORE first remote write (zero writes)
    for mode in ("additive", "replace"):
        records_before = list(client.list_records("holdings"))
        with pytest.raises(ValueError, match="cannot round-trip losslessly"):
            feishu.upsert_holdings_bulk(
                [
                    Holding(
                        asset_id="MSFT",
                        asset_name="Microsoft",
                        asset_type=AssetType.US_STOCK,
                        account="lx",
                        broker="IBKR",
                        quantity=Decimal("5"),
                        avg_cost=2.34,
                        currency="USD",
                    ),
                    Holding(
                        asset_id="NVDA" if mode == "additive" else "AAPL",
                        asset_name="Lossy",
                        asset_type=AssetType.US_STOCK,
                        account="lx",
                        broker="IBKR",
                        quantity=lossy_qty,
                        avg_cost=1.23,
                        currency="USD",
                    ),
                ],
                mode=mode,
            )
        assert client.list_records("holdings") == records_before

    # 4. Snapshot batch_upsert_holding_snapshots rejects lossy quantity with zero writes;
    #    lossless snapshot converges on retry (created=1 then updated=0, unchanged=1).
    lossy_snap = HoldingSnapshot(
        as_of="2026-06-25",
        account="lx",
        asset_id="AAPL",
        broker="IBKR",
        quantity=lossy_qty,
        currency="CNY",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("12345.12"),
        avg_cost=Decimal("1.2345"),
        dedup_key="lx:2026-06-25:IBKR:AAPL",
    )
    with pytest.raises(ValueError, match="cannot round-trip losslessly"):
        feishu.batch_upsert_holding_snapshots([lossy_snap], dry_run=False)
    assert client.list_records("holdings_snapshot") == []

    exact_snap = HoldingSnapshot(
        as_of="2026-06-25",
        account="lx",
        asset_id="AAPL",
        broker="IBKR",
        quantity=Decimal("12345.125"),
        currency="CNY",
        price=Decimal("1"),
        cny_price=Decimal("1"),
        market_value_cny=Decimal("12345.13"),
        avg_cost=Decimal("1.2345"),
        dedup_key="lx:2026-06-25:IBKR:AAPL",
    )
    first_snap = feishu.batch_upsert_holding_snapshots([exact_snap], dry_run=False)
    assert first_snap["created"] == 1 and first_snap["updated"] == 0
    retry_snap = feishu.batch_upsert_holding_snapshots([exact_snap], dry_run=False)
    assert retry_snap["created"] == 0 and retry_snap["updated"] == 0 and retry_snap["unchanged"] == 1

    # 5. Real remote quantity drift detection remains strict
    orig_create = client.create_record

    def _drift_qty_create(table_name: str, fields: dict):
        drifted = dict(fields)
        if table_name == "holdings" and drifted.get("asset_id") == "DRIFTQTY":
            drifted["quantity"] = 10.6
        return orig_create(table_name, drifted)

    client.create_record = _drift_qty_create  # type: ignore[method-assign]
    try:
        with pytest.raises(HoldingMutationProofError):
            feishu.upsert_holding(
                Holding(
                    asset_id="DRIFTQTY",
                    asset_name="Drift Qty",
                    asset_type=AssetType.US_STOCK,
                    account="lx",
                    broker="IBKR",
                    quantity=Decimal("10.5"),
                    avg_cost=Decimal("1.23"),
                    currency="USD",
                )
            )
    finally:
        client.create_record = orig_create  # type: ignore[method-assign]

    # 6. SQLite control: exact 12dp quantity + 8dp avg_cost continue to round-trip and converge on retry
    sqlite_storage = _make_sqlite_storage(tmp_path)
    sqlite_created = sqlite_storage.upsert_holding(
        Holding(
            asset_id="AAPL",
            asset_name="Apple",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=lossy_qty,
            avg_cost=Decimal("1.23456789"),
            currency="USD",
        )
    )
    assert sqlite_created.exact_quantity == lossy_qty
    assert sqlite_created.exact_avg_cost == Decimal("1.23456789")
    sq_snap_1 = sqlite_storage.batch_upsert_holding_snapshots([lossy_snap], dry_run=False)
    assert sq_snap_1["created"] == 1
    sq_snap_2 = sqlite_storage.batch_upsert_holding_snapshots([lossy_snap], dry_run=False)
    assert sq_snap_2["created"] == 0 and sq_snap_2["updated"] == 0 and sq_snap_2["unchanged"] == 1
    sq_read = sqlite_storage.list_holding_snapshots_fresh(account="lx", as_of="2026-06-25")[0]
    assert sq_read.exact_quantity == lossy_qty
    assert sq_read.exact_avg_cost == Decimal("1.2345")


def test_finding_36_holding_patch_and_target_replace_sync_exact_values_on_both_backends(tmp_path):
    """Finding 36: dataclasses.replace on HoldingPatch/HoldingTarget syncs exact_values, clears cost, preserves metadata-only precision, and rejects contradictions."""
    import dataclasses
    from src.domain.holding_mutations import (
        EMPTY_HOLDING_DIGEST,
        HoldingIdentity,
        HoldingPatch,
        HoldingTarget,
    )

    _client = _InMemoryFeishuClient()
    feishu = FeishuStorage(client=_client)
    sqlite_storage = _make_sqlite_storage(tmp_path)

    # 1. Dual-backend quantity replace: HoldingPatch.from_base(h, quantity=20) -> replace(p, quantity=30) writes 30
    feishu_aapl = feishu.upsert_holding(
        Holding(
            asset_id="AAPL",
            asset_name="Apple",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=Decimal("10"),
            avg_cost=Decimal("1.23"),
            currency="USD",
        )
    )
    p_feishu = HoldingPatch.from_base(feishu_aapl, quantity=20)
    q_feishu = dataclasses.replace(p_feishu, quantity=30)
    assert q_feishu.values == {"quantity": 30.0}
    assert q_feishu.exact_values == {"quantity": "30"}
    assert q_feishu.exact_quantity == Decimal("30")
    res_feishu = feishu.apply_holding_patch(q_feishu)
    assert res_feishu.exact_quantity == Decimal("30")
    assert feishu.get_holding_fresh("AAPL", account="lx", broker="IBKR").exact_quantity == Decimal("30")

    sqlite_cash = sqlite_storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="IBKR",
            quantity=Decimal("10"),
            currency="CNY",
        )
    )
    p_sql_cash = HoldingPatch.from_base(sqlite_cash, quantity=20)
    q_sql_cash = dataclasses.replace(p_sql_cash, quantity=30)
    assert q_sql_cash.values == {"quantity": 30.0}
    assert q_sql_cash.exact_values == {"quantity": "30"}
    res_sql_cash = sqlite_storage.apply_holding_patch(q_sql_cash)
    assert res_sql_cash.exact_quantity == Decimal("30")
    assert sqlite_storage.get_holding_fresh("CNY-CASH", account="lx", broker="IBKR").exact_quantity == Decimal("30")

    # 2. Dual-backend avg_cost clear via dataclasses.replace(p, avg_cost=None)
    fresh_feishu_aapl = feishu.get_holding_fresh("AAPL", account="lx", broker="IBKR")
    p_feishu_cost = HoldingPatch.from_base(fresh_feishu_aapl, avg_cost=Decimal("2.34"))
    q_feishu_clear = dataclasses.replace(p_feishu_cost, avg_cost=None)
    assert q_feishu_clear.avg_cost is None and q_feishu_clear.exact_avg_cost is None
    cleared_feishu = feishu.apply_holding_patch(q_feishu_clear)
    assert cleared_feishu.avg_cost is None and cleared_feishu.exact_avg_cost is None

    sqlite_aapl = sqlite_storage.upsert_holding(
        Holding(
            asset_id="AAPL",
            asset_name="Apple",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=Decimal("10"),
            avg_cost=Decimal("1.23456789"),
            currency="USD",
        )
    )
    p_sql_cost = HoldingPatch.from_base(sqlite_aapl, avg_cost=Decimal("2.34567891"))
    q_sql_clear = dataclasses.replace(p_sql_cost, avg_cost=None)
    assert q_sql_clear.avg_cost is None and q_sql_clear.exact_avg_cost is None
    cleared_sql = sqlite_storage.apply_holding_patch(q_sql_clear)
    assert cleared_sql.avg_cost is None and cleared_sql.exact_avg_cost is None

    # 3. Metadata-only dataclasses.replace preserves 12dp quantity & 8dp avg_cost; same-float Decimal tail replace updates
    exact_qty_1 = Decimal("123456789012.123456789012")
    exact_qty_2 = Decimal("123456789012.123456789013")
    exact_cost = Decimal("10.12345678")
    fresh_sql_aapl = sqlite_storage.get_holding_fresh("AAPL", account="lx", broker="IBKR")
    p_hi = HoldingPatch.from_base(fresh_sql_aapl, quantity=exact_qty_1, avg_cost=exact_cost)
    q_meta = dataclasses.replace(p_hi, asset_name="Apple Renamed")
    assert q_meta.exact_quantity == exact_qty_1
    assert q_meta.exact_avg_cost == exact_cost
    patched_meta = sqlite_storage.apply_holding_patch(q_meta)
    assert patched_meta.asset_name == "Apple Renamed"
    assert patched_meta.exact_quantity == exact_qty_1
    assert patched_meta.exact_avg_cost == exact_cost

    fresh_after_meta = sqlite_storage.get_holding_fresh("AAPL", account="lx", broker="IBKR")
    p_hi2 = HoldingPatch.from_base(fresh_after_meta, quantity=exact_qty_1, avg_cost=exact_cost)
    q_tail = dataclasses.replace(p_hi2, quantity=exact_qty_2)
    assert q_tail.exact_quantity == exact_qty_2
    assert q_tail.exact_avg_cost == exact_cost
    patched_tail = sqlite_storage.apply_holding_patch(q_tail)
    assert patched_tail.exact_quantity == exact_qty_2
    assert patched_tail.exact_avg_cost == exact_cost

    # 4. Sibling HoldingTarget dataclasses.replace & Holding.model_copy empty-string clear
    fresh_sql_t = sqlite_storage.get_holding_fresh("AAPL", account="lx", broker="IBKR")
    cleared_copy = fresh_sql_t.model_copy(update={"avg_cost": ""})
    assert cleared_copy.avg_cost is None and cleared_copy.exact_avg_cost is None

    base_target = HoldingTarget.from_holdings(
        base=fresh_sql_t,
        target=fresh_sql_t.model_copy(update={"quantity": exact_qty_1}),
        owned_fields={"quantity"},
    )
    target_meta_replace = dataclasses.replace(base_target, owned_fields={"quantity", "asset_name"})
    assert target_meta_replace.exact_quantity == exact_qty_1
    assert target_meta_replace.exact_avg_cost == exact_cost

    target_qty_replace = dataclasses.replace(
        base_target,
        values={**base_target.values, "quantity": 45},
    )
    assert target_qty_replace.exact_quantity == Decimal("45")
    assert target_qty_replace.exact_avg_cost == exact_cost
    replaced_t = sqlite_storage.replace_holding(target_qty_replace)
    assert replaced_t.exact_quantity == Decimal("45")

    target_clear_cost = dataclasses.replace(
        base_target,
        values={**base_target.values, "avg_cost": None},
        owned_fields={"quantity", "avg_cost"},
    )
    assert target_clear_cost.values["avg_cost"] is None and target_clear_cost.exact_avg_cost is None

    # 5. Explicit contradictions between public values and exact_values are rejected
    with pytest.raises(ValueError, match="disagrees with exact_values"):
        HoldingPatch.from_base(fresh_feishu_aapl, quantity=30, exact_values={"quantity": "20"})
    with pytest.raises(ValueError, match="disagrees with exact_values"):
        HoldingTarget(
            identity=HoldingIdentity("AAPL", "lx", "IBKR"),
            values={
                "asset_name": "Apple",
                "asset_type": "us_stock",
                "quantity": 30,
                "avg_cost": None,
                "contract_multiplier": None,
                "currency": "USD",
                "asset_class": None,
                "industry": None,
                "tag": (),
            },
            owned_fields=frozenset({"asset_name", "asset_type", "quantity", "currency"}),
            base_record_id=None,
            base_digest=EMPTY_HOLDING_DIGEST,
            exact_values={"quantity": "20"},
        )


def test_finding_37_feishu_direct_holding_target_rejects_unprojected_avg_cost_before_write():
    """Finding 37: Direct & payload-roundtripped HoldingTarget with >2dp avg_cost is rejected on Feishu with zero writes."""
    from src.domain.holding_mutations import (
        EMPTY_HOLDING_DIGEST,
        HoldingIdentity,
        HoldingMutationProofError,
        HoldingTarget,
        holding_state_digest,
    )

    client = _InMemoryFeishuClient()
    feishu = FeishuStorage(client=client)

    # 1. Direct create HoldingTarget with avg_cost=1.2345 (direct and after to_payload/from_payload) -> zero writes
    direct_create = HoldingTarget(
        identity=HoldingIdentity("AAPL", "lx", "IBKR"),
        values={
            "asset_name": "Apple",
            "asset_type": "us_stock",
            "quantity": 10,
            "avg_cost": 1.2345,
            "contract_multiplier": None,
            "currency": "USD",
            "asset_class": None,
            "industry": None,
            "tag": (),
        },
        owned_fields=frozenset({"asset_name", "asset_type", "quantity", "avg_cost", "currency"}),
        base_record_id=None,
        base_digest=EMPTY_HOLDING_DIGEST,
    )
    roundtripped_create = HoldingTarget.from_payload(direct_create.to_payload())

    for candidate in (direct_create, roundtripped_create):
        with pytest.raises(ValueError, match="exceeds 2-decimal persistence precision"):
            feishu.replace_holding(candidate)
        assert client.list_records("holdings") == []

    # 2. Ordinary Holding input still projects avg_cost to 2dp (1.23) and succeeds
    created = feishu.replace_holding(
        Holding(
            asset_id="AAPL",
            asset_name="Apple",
            asset_type=AssetType.US_STOCK,
            account="lx",
            broker="IBKR",
            quantity=Decimal("10"),
            avg_cost=Decimal("1.2345"),
            currency="USD",
        )
    )
    assert created.avg_cost == 1.23 and created.exact_avg_cost == Decimal("1.23")
    assert len(client.list_records("holdings")) == 1

    # 3. Direct update HoldingTarget with avg_cost=2.3456 (direct and after payload roundtrip) -> zero updates
    fresh = feishu.get_holding_fresh("AAPL", account="lx", broker="IBKR")
    direct_update = HoldingTarget(
        identity=HoldingIdentity("AAPL", "lx", "IBKR"),
        values={
            "asset_name": "Apple",
            "asset_type": "us_stock",
            "quantity": 10,
            "avg_cost": 2.3456,
            "contract_multiplier": None,
            "currency": "USD",
            "asset_class": None,
            "industry": None,
            "tag": (),
        },
        owned_fields=frozenset({"avg_cost"}),
        base_record_id=fresh.record_id,
        base_digest=holding_state_digest(fresh),
    )
    roundtripped_update = HoldingTarget.from_payload(direct_update.to_payload())

    for candidate in (direct_update, roundtripped_update):
        with pytest.raises(ValueError, match="exceeds 2-decimal persistence precision"):
            feishu.replace_holding(candidate)
        still_fresh = feishu.get_holding_fresh("AAPL", account="lx", broker="IBKR")
        assert still_fresh.avg_cost == 1.23 and still_fresh.exact_avg_cost == Decimal("1.23")

    # 4. Real remote avg_cost drift still rejected with HoldingMutationProofError
    projected_update = HoldingTarget(
        identity=HoldingIdentity("AAPL", "lx", "IBKR"),
        values={
            "asset_name": "Apple",
            "asset_type": "us_stock",
            "quantity": 10,
            "avg_cost": 2.35,
            "contract_multiplier": None,
            "currency": "USD",
            "asset_class": None,
            "industry": None,
            "tag": (),
        },
        owned_fields=frozenset({"avg_cost"}),
        base_record_id=fresh.record_id,
        base_digest=holding_state_digest(fresh),
    )
    orig_update = client.update_record

    def _drift_cost_update(table_name: str, record_id: str, fields: dict):
        drifted = dict(fields)
        if table_name == "holdings":
            drifted["avg_cost"] = 9.99
        return orig_update(table_name, record_id, drifted)

    client.update_record = _drift_cost_update  # type: ignore[method-assign]
    try:
        with pytest.raises(HoldingMutationProofError):
            feishu.replace_holding(projected_update)
    finally:
        client.update_record = orig_update  # type: ignore[method-assign]


def test_finding_42_unauthorized_asset_type_cannot_bypass_mmf_precision(tmp_path):
    """Finding 42: Unowned asset_type in HoldingTarget.values cannot bypass MMF 2-decimal precision."""
    import dataclasses
    from src.domain.holding_mutations import HoldingTarget

    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.upsert_holding(
        Holding(
            asset_id="SGOV",
            asset_name="iShares 0-3 Month Treasury Bond ETF",
            asset_type=AssetType.MMF,
            account="lx",
            broker="IBKR",
            quantity=Decimal("1"),
            currency="USD",
        )
    )
    base = storage.get_holding_fresh("SGOV", account="lx", broker="IBKR")
    assert base is not None and base.asset_type == AssetType.MMF

    # 1. Direct target owning only quantity with 3 decimals -> rejected with CASH_PRECISION_EXCEEDED
    desired_qty = base.model_copy(update={"quantity": Decimal("1.234")})
    orig_target = HoldingTarget.from_holdings(
        base=base,
        target=desired_qty,
        owned_fields={"quantity"},
    )
    with pytest.raises(NumericDomainError) as exc_orig:
        storage.replace_holding(orig_target)
    assert exc_orig.value.code == "CASH_PRECISION_EXCEEDED"

    # 2. Forged target via dataclasses.replace changing unowned asset_type to us_stock -> STILL rejected
    forged_values = dict(orig_target.values)
    forged_values["asset_type"] = "us_stock"
    forged_target = dataclasses.replace(orig_target, values=forged_values)
    assert forged_target.owned_fields == frozenset({"quantity"})
    with pytest.raises(NumericDomainError) as exc_forged:
        storage.replace_holding(forged_target)
    assert exc_forged.value.code == "CASH_PRECISION_EXCEEDED"
    still_mmf = storage.get_holding_fresh("SGOV", account="lx", broker="IBKR")
    assert still_mmf is not None
    assert still_mmf.asset_type == AssetType.MMF
    assert still_mmf.exact_quantity == Decimal("1")

    # 3. Authorized type transition owning both asset_type and quantity -> allowed and persisted consistently
    desired_retyped = base.model_copy(
        update={"asset_type": AssetType.US_STOCK, "quantity": Decimal("1.234")}
    )
    retyped_target = HoldingTarget.from_holdings(
        base=base,
        target=desired_retyped,
        owned_fields={"asset_type", "quantity"},
    )
    updated = storage.replace_holding(retyped_target)
    assert updated.asset_type == AssetType.US_STOCK
    assert updated.exact_quantity == Decimal("1.234")

    # 4. Reverse check: re-typing back to MMF without fixing 3-decimal quantity -> rejected
    back_to_mmf = HoldingTarget.from_holdings(
        base=updated,
        target=updated.model_copy(update={"asset_type": AssetType.MMF}),
        owned_fields={"asset_type"},
    )
    with pytest.raises(NumericDomainError) as exc_back:
        storage.replace_holding(back_to_mmf)
    assert exc_back.value.code == "CASH_PRECISION_EXCEEDED"


def test_finding_43_holding_target_payload_roundtrip_preserves_lossy_cost_decision(tmp_path):
    """Finding 43: HoldingTarget to_payload/from_payload round-trip preserves exact vs lossy avg_cost authority."""
    from src.domain.holding_mutations import HoldingTarget
    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")

    def _seed_stock(asset_id: str) -> Holding:
        storage.upsert_holding(
            Holding(
                asset_id=asset_id,
                asset_name=f"Stock {asset_id}",
                asset_type=AssetType.US_STOCK,
                account="lx",
                broker="IBKR",
                quantity=Decimal("10"),
                avg_cost=Decimal("1.2345"),
                currency="USD",
            )
        )
        got = storage.get_holding_fresh(asset_id, account="lx", broker="IBKR")
        assert got is not None and got.exact_avg_cost == Decimal("1.2345")
        return got

    # Direction 1: Explicit Decimal('1.23') allowed BOTH directly and after payload round-trip
    base_dec_1 = _seed_stock("F43_DEC_DIRECT")
    target_dec_1 = HoldingTarget.from_holdings(
        base=base_dec_1,
        target=base_dec_1.model_copy(update={"avg_cost": Decimal("1.23")}),
        owned_fields={"avg_cost"},
    )
    assert "avg_cost" not in target_dec_1.lossy_float_fields
    res_dec_direct = storage.replace_holding(target_dec_1)
    assert res_dec_direct.exact_avg_cost == Decimal("1.23")

    base_dec_2 = _seed_stock("F43_DEC_REPLAY")
    target_dec_2 = HoldingTarget.from_holdings(
        base=base_dec_2,
        target=base_dec_2.model_copy(update={"avg_cost": Decimal("1.23")}),
        owned_fields={"avg_cost"},
    )
    replayed_dec = HoldingTarget.from_payload(target_dec_2.to_payload())
    assert replayed_dec == target_dec_2
    assert replayed_dec.lossy_float_fields == target_dec_2.lossy_float_fields
    assert "avg_cost" not in replayed_dec.lossy_float_fields
    res_dec_replay = storage.replace_holding(replayed_dec)
    assert res_dec_replay.exact_avg_cost == Decimal("1.23")

    # Direction 2: Lossy float 1.2346 rejected BOTH directly and after payload round-trip
    base_flt = _seed_stock("F43_FLT")
    target_flt = HoldingTarget.from_holdings(
        base=base_flt,
        target=base_flt.model_copy(update={"avg_cost": 1.2346}),
        owned_fields={"avg_cost"},
    )
    assert "avg_cost" in target_flt.lossy_float_fields
    replayed_flt = HoldingTarget.from_payload(target_flt.to_payload())
    assert replayed_flt == target_flt
    assert replayed_flt.lossy_float_fields == target_flt.lossy_float_fields
    assert "avg_cost" in replayed_flt.lossy_float_fields

    with pytest.raises(HoldingMutationConflictError, match="refusing lossy float overwrite"):
        storage.replace_holding(target_flt)
    with pytest.raises(HoldingMutationConflictError, match="refusing lossy float overwrite"):
        storage.replace_holding(replayed_flt)
    assert storage.get_holding_fresh("F43_FLT", account="lx", broker="IBKR").exact_avg_cost == Decimal("1.2345")

    # Direction 3: Metadata-only edit replay preserves exact avg_cost 1.2345
    base_meta = _seed_stock("F43_META")
    target_meta = HoldingTarget.from_holdings(
        base=base_meta,
        target=base_meta.model_copy(update={"asset_name": "Renamed Stock"}),
        owned_fields={"asset_name"},
    )
    replayed_meta = HoldingTarget.from_payload(target_meta.to_payload())
    res_meta = storage.replace_holding(replayed_meta)
    assert res_meta.asset_name == "Renamed Stock"
    assert res_meta.exact_avg_cost == Decimal("1.2345")

    # Direction 4: Legacy payload (no lossy_float_fields key, no exact_values) is conservatively treated as lossy
    base_leg = _seed_stock("F43_LEGACY")
    legacy_payload = HoldingTarget.from_holdings(
        base=base_leg,
        target=base_leg.model_copy(update={"avg_cost": Decimal("1.23")}),
        owned_fields={"avg_cost"},
    ).to_payload()
    legacy_payload.pop("lossy_float_fields", None)
    legacy_payload.pop("exact_values", None)
    replayed_legacy = HoldingTarget.from_payload(legacy_payload)
    assert "avg_cost" in replayed_legacy.lossy_float_fields
    with pytest.raises(HoldingMutationConflictError, match="refusing lossy float overwrite"):
        storage.replace_holding(replayed_legacy)


def test_finding_46_non_integer_contract_multiplier_rejected_in_patch_and_target(tmp_path):
    """Finding 46: Non-integer contract_multiplier (including near-integer Decimals) is rejected before int coercion."""
    storage = _make_sqlite_storage(tmp_path)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.upsert_holding(
        Holding(
            asset_id="US.AAPL260619C200000",
            asset_name="AAPL Call",
            asset_type=AssetType.OPTION,
            account="lx",
            broker="IBKR",
            quantity=Decimal("2"),
            avg_cost=Decimal("5.25"),
            contract_multiplier=50,
            currency="USD",
        )
    )
    base = storage.get_holding_fresh("US.AAPL260619C200000", account="lx", broker="IBKR")
    assert base is not None and base.contract_multiplier == 50

    # 1. Near-integer Decimals (both 16-digit and >28-digit fractional tails) rejected at domain layer
    for bad_mult in (
        Decimal("100.0000000000000001"),
        Decimal("100.000000000000000000000000000001"),
        "100.0000000000000001",
        100.5,
        0,
        -10,
    ):
        with pytest.raises(ValueError, match="contract_multiplier must be a positive integer"):
            HoldingPatch.from_base(base, contract_multiplier=bad_mult)
    assert storage.get_holding_fresh("US.AAPL260619C200000", account="lx", broker="IBKR").contract_multiplier == 50

    # 2. Valid integer bounds (1, 100.00, 1000000) accepted and persisted as exact int
    for good_mult, expected_int in (
        (Decimal("1"), 1),
        (Decimal("100.00"), 100),
        (Decimal("1000000"), 1000000),
    ):
        cur = storage.get_holding_fresh("US.AAPL260619C200000", account="lx", broker="IBKR")
        patch = HoldingPatch.from_base(cur, contract_multiplier=good_mult)
        assert patch.values["contract_multiplier"] == expected_int
        applied = storage.apply_holding_patch(patch)
        assert applied.contract_multiplier == expected_int

    # 3. Exceeding SQLite upper bound (10^6 + 1) rejected by SQLite repository numeric domain check
    cur = storage.get_holding_fresh("US.AAPL260619C200000", account="lx", broker="IBKR")
    too_large_patch = HoldingPatch.from_base(cur, contract_multiplier=Decimal("1000001"))
    with pytest.raises(NumericDomainError) as exc_large:
        storage.apply_holding_patch(too_large_patch)
    assert exc_large.value.code == "NUMERIC_PRECISION_EXCEEDED"
