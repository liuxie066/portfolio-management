"""PR-1 regression tests for storage protocol, factory, and Feishu decoupling."""
from __future__ import annotations

import hashlib
import inspect
from contextlib import nullcontext
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import skill_api
from scripts import migrate_schema, pm
from src import config
from src.app.account_service import AccountService
from src.app.cash_flow_effect_receipt_service import CashFlowEffectReceiptService
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.cash_flow_event_service import CashFlowEventTarget
from src.app.cash_flow_receipt_service import CashFlowReceiptService
from src.app.cash_flow_summary_service import CashFlowSummaryService
from src.app.cash_service import CashService
from src.app.futu_sync_receipt_service import FutuSyncReceiptService
from src.app.holding_change_monitor_service import HoldingChangeMonitorService
from src.app.holding_event_inbox_service import HoldingEventInboxService
from src.app.holdings_event_service import HoldingsEventTarget
from src.app.holdings_nav_preflight_service import HoldingsNavPreflightService
from src.app.holdings_receipt_service import HoldingsReceiptService
from src.app.holdings_reconciliation_service import HoldingsReconciliationService
from src.app.nav_history_receipt_service import NavHistoryReceiptService
from src.app.nav_receipt_outbox_service import NavReceiptOutboxService
from src.app.operation_receipt_outbox_service import OperationReceiptOutboxService
from src.app.operation_state_store import OperationStateStore
from src.domain.cash_flow_contracts import ManualCashFlowFacts, RawCashFlowRecord
from src.domain.holdings import RawHoldingRecord
from src.feishu_client import FeishuClient
from src.feishu_storage import FeishuStorage
from src.maintenance.nav_history_repair import cash_restatement, common, context as repair_context
from src.models import AssetClass, AssetType, Holding, Industry, NAVHistory, PriceCache
from src.pricing.cache import PriceCachePolicy
from src.process_lock import holdings_observation_lock, sqlite_holdings_observation_lock_key
from src.service.application import PortfolioService
from src.storage import (
    AccountSourcesDiscovery,
    FeishuBackendRequiredError,
    PortfolioStorageProtocol,
    UnsupportedStorageOperationError,
    create_storage,
)


@pytest.fixture(autouse=True)
def _reset_config_cache():
    yield
    config.reload_config()


def _clear_feishu_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, yaml_body: str = "{}\n") -> Path:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml_body, encoding="utf-8")
    monkeypatch.setenv(config.CONFIG_FILE_ENV, str(cfg))
    for env_var in set(config.ENV_MAP.values()) | {
        item for group in config.ENV_FALLBACKS.values() for item in group
    }:
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.delenv("PM_REQUIRE_SECURE_FEISHU_CREDENTIALS", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    config.reload_config()
    return cfg


def _forbid_feishu_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        FeishuClient,
        "__init__",
        lambda *_a, **_kw: pytest.fail("FeishuClient must not be constructed"),
    )


class _FakeNonFeishuStorage:
    """Minimal non-Feishu protocol storage with NO .client and NO _convert_raw_holdings."""

    backend_name = "sqlite"
    supports_atomic_nav_snapshot = True

    def __init__(self, *, holdings=None, raw_holdings=None, raw_cash_flows=None, snapshots=None, nav_rows=None):
        self.initialized = False
        self._holdings = list(holdings or [])
        self._raw_holdings = list(raw_holdings or [])
        self._raw_cash_flows = list(raw_cash_flows or [])
        self._snapshots = list(snapshots or [])
        self._nav_rows = list(nav_rows or [])
        self.patched_maintenance: list[tuple[str, dict, bool]] = []
        self.patched_restatements: list[dict] = []
        self.convert_calls = 0

    def initialize(self) -> None:
        self.initialized = True

    def list_account_sources(self, *, deadline: float | None = None) -> AccountSourcesDiscovery:
        self.last_deadline = deadline
        return AccountSourcesDiscovery(
            sources={
                "holdings": ["hb", "lx"],
                "transactions": [],
                "cash_flow": ["lx"],
            },
            warnings=[{"source": "nav_history", "error": "temporary read timeout"}],
        )

    def get_holdings(self, account=None, asset_type=None, include_empty=False, *, deadline=None):
        del asset_type, include_empty, deadline
        if account is None:
            return list(self._holdings)
        return [h for h in self._holdings if h.account == account]

    def get_raw_holdings(self, *, account=None, record_id=None, deadline=None, require_complete=False):
        del deadline, require_complete
        rows = list(self._raw_holdings)
        if account is not None:
            rows = [r for r in rows if str(r.raw_fields.get("account") or "").strip() == account]
        if record_id is not None:
            rows = [r for r in rows if r.record_id == record_id]
        return rows

    def convert_raw_holdings(self, records):
        self.convert_calls += 1
        result = []
        for record in records:
            fields = dict(record.raw_fields)
            result.append(
                Holding(
                    record_id=record.record_id,
                    asset_id=str(fields["asset_id"]),
                    asset_name=str(fields["asset_name"]),
                    asset_type=AssetType(fields["asset_type"]),
                    account=str(fields["account"]),
                    broker=str(fields["broker"]),
                    quantity=float(fields["quantity"]),
                    currency=str(fields["currency"]),
                    asset_class=AssetClass(fields["asset_class"]),
                    industry=Industry(fields["industry"]),
                )
            )
        return result

    def get_raw_cash_flows(self, *, account=None, record_id=None, require_complete=False):
        del require_complete
        rows = list(self._raw_cash_flows)
        if account is not None:
            rows = [r for r in rows if str(r.raw_fields.get("account") or "").strip() == account]
        if record_id is not None:
            rows = [r for r in rows if r.record_id == record_id]
        return rows

    def audit_cash_flow_duplicates(self, *, account=None):
        return {"success": True, "account": account, "duplicate_groups": [], "backend": self.backend_name}

    def get_nav_history(self, account, days=365, *, fresh=False):
        del account, days, fresh
        return []

    def list_holding_snapshots_raw_since(self, *, account: str, start_as_of: str):
        return [
            row
            for row in self._snapshots
            if row.get("account") == account and str(row.get("as_of") or "") >= start_as_of
        ]

    def read_nav_maintenance_rows(self, account: str):
        return [row for row in self._nav_rows if row["nav"].account == account]

    def patch_nav_maintenance_fields(self, record_id: str, field_states, dry_run: bool = False):
        self.patched_maintenance.append((record_id, dict(field_states), dry_run))
        return {"record_id": record_id, "dry_run": dry_run}

    def patch_nav_cash_restatement(self, *, account: str, record_id: str, expected, target):
        self.patched_restatements.append(
            {"account": account, "record_id": record_id, "expected": expected, "target": target}
        )
        return {"record_id": record_id}


def test_protocol_signatures_match_feishu_storage_and_satisfy_real_consumers():
    """Finding 01: protocol parameter signatures must exactly match FeishuStorage & consumers."""
    proto_methods = [
        name
        for name, val in PortfolioStorageProtocol.__dict__.items()
        if not name.startswith("_") and callable(val)
    ]
    assert proto_methods

    mismatches = []
    for name in sorted(proto_methods):
        proto_sig = inspect.signature(getattr(PortfolioStorageProtocol, name))
        impl_sig = inspect.signature(getattr(FeishuStorage, name))
        proto_params = [
            (p.name, p.kind, p.default)
            for p in proto_sig.parameters.values()
        ]
        impl_params = [
            (p.name, p.kind, p.default)
            for p in impl_sig.parameters.values()
        ]
        if proto_params != impl_params:
            mismatches.append((name, proto_params, impl_params))
    assert mismatches == []

    # Verify protocol rejects nonexistent dry_run on replace_holding.
    with pytest.raises(TypeError):
        inspect.signature(PortfolioStorageProtocol.replace_holding).bind(
            object(), object(), dry_run=True
        )

    # Real consumer contract #1: CashService(Mock(spec_set=PortfolioStorageProtocol)).get_cash
    cash_holding = Holding(
        record_id="r_cash",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        account="lx",
        broker="IBKR",
        quantity=500.0,
        currency="CNY",
        asset_class=AssetClass.CASH,
        industry=Industry.CASH,
    )
    proto_storage = Mock(spec_set=PortfolioStorageProtocol)
    proto_storage.get_holdings_fresh.return_value = [cash_holding]
    cash_res = CashService(proto_storage).get_cash("lx")
    assert cash_res["success"] is True
    assert cash_res["by_currency"] == {"CNY": 500.0}
    proto_storage.get_holdings_fresh.assert_called_once()

    # Real consumer contract #2: PriceCachePolicy read & write with PriceCache model
    cached = PriceCache(
        asset_id="00700",
        asset_name="腾讯控股",
        asset_type=AssetType.HK_STOCK,
        price=400.0,
        currency="HKD",
        cny_price=368.0,
        exchange_rate=0.92,
        data_source="tencent",
    )
    proto_storage.get_price.return_value = cached
    policy = PriceCachePolicy(storage=proto_storage, enabled=True, writable=True)
    got = policy.get(
        "00700",
        accept_stale=True,
        max_stale_after_expiry_sec=300,
    )
    assert got is not None and got.to_payload()["price"] == 400.0
    proto_storage.get_price.assert_called_once_with(
        "00700",
        allow_expired=True,
        max_stale_after_expiry_sec=300,
    )
    policy.save("00700", got)
    saved_arg = proto_storage.save_price.call_args.args[0]
    assert isinstance(saved_arg, PriceCache)
    assert saved_arg.asset_id == "00700"


def test_create_storage_default_feishu_and_rejects_unimplemented_sqlite_and_blank_env(tmp_path, monkeypatch):
    """Findings 01 & 04: factory defaults, sqlite refusal, and whitespace env fail-closed."""
    _clear_feishu_env(monkeypatch, tmp_path)
    fake_client = SimpleNamespace(list_records=Mock(return_value=[]))
    storage = create_storage(feishu_client=fake_client)
    assert isinstance(storage, FeishuStorage)
    assert isinstance(storage, PortfolioStorageProtocol)
    assert storage.backend_name == "feishu"
    assert storage.supports_atomic_nav_snapshot is False

    with pytest.raises(UnsupportedStorageOperationError):
        _ = storage.accounts
    with pytest.raises(UnsupportedStorageOperationError):
        _ = storage.groups

    _forbid_feishu_client(monkeypatch)

    # File specifies sqlite; whitespace-only env MUST NOT downgrade to feishu or construct FeishuClient.
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    monkeypatch.setenv("PM_STORAGE_BACKEND", "   ")
    with pytest.raises(ValueError, match="unsupported storage.backend"):
        config.get_storage_backend()
    with pytest.raises(ValueError, match="unsupported storage.backend"):
        create_storage()

    # Empty string env behaves as unset -> preserves config.yaml 'sqlite'.
    monkeypatch.setenv("PM_STORAGE_BACKEND", "")
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path))
    assert config.get_storage_backend() == "sqlite"
    with pytest.raises(RuntimeError, match="not initialized"):
        create_storage()
    assert not (tmp_path / "portfolio.sqlite3").exists()

    from src.storage.sqlite.backup import init_sqlite_storage

    init_sqlite_storage(cutover_date="2026-01-01", data_dir=tmp_path, confirm=True)
    sqlite_storage = create_storage()
    from src.storage.sqlite import SqliteStorage

    assert isinstance(sqlite_storage, SqliteStorage)
    assert isinstance(sqlite_storage, PortfolioStorageProtocol)
    assert sqlite_storage.backend_name == "sqlite"
    assert sqlite_storage.supports_atomic_nav_snapshot is True

    # Explicit whitespace / empty backend argument is rejected uniformly.
    for bad_arg in ("", "   ", "mysql"):
        with pytest.raises(ValueError, match="unsupported storage.backend"):
            create_storage(backend=bad_arg)

    # Whitespace-only YAML value is also rejected fail-closed.
    _clear_feishu_env(monkeypatch, tmp_path, 'storage:\n  backend: "   "\n')
    with pytest.raises(ValueError, match="unsupported storage.backend"):
        config.get_storage_backend()


def test_skill_api_multi_account_hot_cache_invalidation_and_init_db_contracts(tmp_path, monkeypatch):
    """Findings 05 & 06: cache backend checks & init_db required initialization before cash writes."""
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    _forbid_feishu_client(monkeypatch)

    fake_storage = _FakeNonFeishuStorage()
    monkeypatch.setattr(skill_api, "create_storage", lambda **_kw: fake_storage)
    monkeypatch.setattr(skill_api, "_skill_instances", {})

    lx = skill_api.get_skill("lx")
    sy = skill_api.get_skill("sy")
    assert lx.storage is fake_storage
    assert sy.storage is fake_storage
    assert not hasattr(lx.storage, "client")

    init_res = skill_api.init_db(account="lx")
    assert init_res["success"] is True
    assert fake_storage.initialized is True
    assert "sqlite" in init_res["message"]

    # Finding 05: Switching backend in the same process must invalidate cached Feishu instances.
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: feishu\n")
    feishu_peer = SimpleNamespace(
        backend_name="feishu",
        client=SimpleNamespace(app_token="tok"),
        get_holdings=Mock(return_value=[]),
    )
    monkeypatch.setattr(skill_api, "create_storage", create_storage)
    monkeypatch.setattr(skill_api, "_skill_instances", {
        "lx": skill_api.PortfolioSkill(account="lx", storage=feishu_peer),
    })
    assert skill_api.get_skill("lx").storage is feishu_peer

    monkeypatch.setenv("PM_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path))
    from src.storage.sqlite import SqliteStorage
    from src.storage.sqlite.backup import init_sqlite_storage

    init_sqlite_storage(cutover_date="2026-01-01", data_dir=tmp_path, confirm=True)

    switched_lx = skill_api.get_skill("lx")
    switched_new = skill_api.get_skill("new_acct")
    assert isinstance(switched_lx.storage, SqliteStorage)
    assert switched_new.storage is switched_lx.storage
    assert not hasattr(switched_lx.storage, "client")

    # Finding 06: init_db must fail before any cash write when initialize is absent, fails, or backend is unknown.
    no_init_sqlite = SimpleNamespace(
        backend_name="sqlite",
        get_holding_fresh=Mock(return_value=None),
        replace_holding=Mock(),
        get_holdings=Mock(return_value=[]),
        get_nav_history=Mock(return_value=[]),
    )
    res_no_init = skill_api.init_db(account="lx", initial_cash=100, broker="IBKR", storage=no_init_sqlite)
    assert res_no_init["success"] is False
    assert "initialize" in res_no_init["error"]
    no_init_sqlite.replace_holding.assert_not_called()

    unknown_storage = SimpleNamespace(
        backend_name="mystery",
        initialize=Mock(),
        get_holding_fresh=Mock(return_value=None),
        replace_holding=Mock(),
        get_holdings=Mock(return_value=[]),
        get_nav_history=Mock(return_value=[]),
    )
    res_unknown = skill_api.init_db(account="lx", initial_cash=100, broker="IBKR", storage=unknown_storage)
    assert res_unknown["success"] is False
    assert "unsupported storage backend" in res_unknown["error"]
    unknown_storage.initialize.assert_not_called()
    unknown_storage.replace_holding.assert_not_called()

    failing_init = SimpleNamespace(
        backend_name="sqlite",
        initialize=Mock(side_effect=RuntimeError("schema init failed")),
        get_holding_fresh=Mock(return_value=None),
        replace_holding=Mock(),
        get_holdings=Mock(return_value=[]),
        get_nav_history=Mock(return_value=[]),
    )
    res_fail = skill_api.init_db(account="lx", initial_cash=100, broker="IBKR", storage=failing_init)
    assert res_fail["success"] is False
    assert "schema init failed" in res_fail["error"]
    failing_init.replace_holding.assert_not_called()


def test_portfolio_service_non_futu_uses_public_convert_raw_holdings_and_backend_source(tmp_path, monkeypatch):
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    _forbid_feishu_client(monkeypatch)

    now_utc = datetime.now(timezone.utc)
    raw_row = RawHoldingRecord(
        record_id="rec_cash_1",
        raw_fields={
            "account": "lx",
            "broker": "IBKR",
            "asset_id": "CNY-CASH",
            "asset_name": "人民币现金",
            "asset_type": "cash",
            "quantity": 1000.0,
            "currency": "CNY",
            "asset_class": AssetClass.CASH.value,
            "industry": Industry.CASH.value,
            "updated_at": "2026/07/26",
        },
        source="sqlite",
        fetched_at=now_utc,
    )
    fake_storage = _FakeNonFeishuStorage(raw_holdings=[raw_row])
    assert not hasattr(fake_storage, "_convert_raw_holdings")

    service = PortfolioService(storage=fake_storage)
    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["success"] is True, result
    assert fake_storage.convert_calls == 1
    assert result["account_status"][0]["status"] == "complete", result["account_status"]
    assert result["scope"]["broker_inventory"]["lx"]["source"] == "sqlite"
    assert result["freshness"]["dataset_ids"] == ["pm.holdings_feishu"]
    assert len(result["holdings"]) == 1

    # Mismatched record.source must still be rejected fail-closed.
    bad_row = RawHoldingRecord(
        record_id="rec_bad",
        raw_fields=dict(raw_row.raw_fields),
        source="feishu",
        fetched_at=now_utc,
    )
    bad_service = PortfolioService(storage=_FakeNonFeishuStorage(raw_holdings=[bad_row]))
    bad_result = bad_service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")
    assert bad_result["account_status"][0]["status"] == "unavailable"


def test_account_service_protocol_discovery_never_reads_client_and_flags_invalid_payload(tmp_path, monkeypatch):
    """Finding 10: no storage.client reflection & None/invalid discovery produces dependency warning."""
    _clear_feishu_env(monkeypatch, tmp_path)
    _forbid_feishu_client(monkeypatch)

    fake_storage = _FakeNonFeishuStorage()
    result = AccountService(storage=fake_storage, default_account="sy").list_accounts(deadline=9999999999.0)

    assert result["success"] is True
    assert result["accounts"] == ["hb", "lx", "sy"]
    assert result["sources"] == {
        "holdings": ["hb", "lx"],
        "transactions": [],
        "cash_flow": ["lx"],
    }
    assert result["warnings"] == [{"source": "nav_history", "error": "temporary read timeout"}]
    assert fake_storage.last_deadline == 9999999999.0

    # Storage without list_account_sources must NEVER access .client.
    class _PoisonClientStorage:
        @property
        def client(self):
            raise AssertionError("AccountService must not access storage.client")

        def get_holdings(self, account=None, include_empty=False):
            assert account is None and include_empty is True
            return [SimpleNamespace(account="lx")]

    holdings_only = AccountService(storage=_PoisonClientStorage()).list_accounts(include_default=False)
    assert holdings_only["accounts"] == ["lx"]
    assert holdings_only["sources"] == {"holdings": ["lx"]}

    # Malformed None discovery result must fail closed and never produce fake or empty overview.
    bad_discovery_storage = SimpleNamespace(list_account_sources=Mock(return_value=None))
    bad_list = AccountService(storage=bad_discovery_storage).list_accounts(include_default=False)
    assert bad_list["success"] is False
    assert bad_list["error_code"] == "PM_SERVICE_UNAVAILABLE"
    assert bad_list["warnings"][0]["source"] == "account_discovery"

    svc = PortfolioService(storage=bad_discovery_storage)
    ev = svc.get_valuation_evidence(accounts=["lx"])
    assert ev["error_code"] == "PM_SERVICE_UNAVAILABLE"

    # Malformed None with default_account set must still fail closed on valuation and overview.
    report_probe = Mock(return_value={"success": True, "overview": {"total_value": 10.0}})
    none_overview_no_default = AccountService(
        storage=bad_discovery_storage,
        default_account=None,
        full_report_func=report_probe,
    ).multi_account_overview()
    assert none_overview_no_default["success"] is False
    assert none_overview_no_default["error_code"] == "PM_SERVICE_UNAVAILABLE"
    report_probe.assert_not_called()

    svc_with_default = PortfolioService(storage=bad_discovery_storage, default_account="lx")
    ev_with_default = svc_with_default.get_valuation_evidence(accounts=["lx"])
    assert ev_with_default["error_code"] == "PM_SERVICE_UNAVAILABLE"

    # Single string source value ("lx") must NEVER be iterated into ["l", "x"].
    for bad_payload in (
        AccountSourcesDiscovery(sources={"holdings": "lx"}, warnings=[]),  # type: ignore[arg-type]
        AccountSourcesDiscovery(sources={"holdings": ["hb"], "cash_flow": "lx"}, warnings=[]),  # type: ignore[arg-type]
        AccountSourcesDiscovery(sources={"holdings": [123]}, warnings=[]),  # type: ignore[list-item]
        AccountSourcesDiscovery(sources={"holdings": ["lx"]}, warnings="bad"),  # type: ignore[arg-type]
        AccountSourcesDiscovery(sources={"holdings": ["lx"]}, warnings=["bad"]),  # type: ignore[list-item]
    ):
        malformed_storage = SimpleNamespace(list_account_sources=Mock(return_value=bad_payload))
        res_list = AccountService(storage=malformed_storage, default_account="sy").list_accounts(
            include_default=True
        )
        assert res_list["success"] is False
        assert res_list["error_code"] == "PM_SERVICE_UNAVAILABLE"
        assert res_list["accounts"] == []
        assert res_list["warnings"][0]["source"] == "account_discovery"

        res_overview = AccountService(
            storage=malformed_storage,
            default_account=None,
            full_report_func=report_probe,
        ).multi_account_overview()
        assert res_overview["success"] is False
        assert res_overview["error_code"] == "PM_SERVICE_UNAVAILABLE"
        report_probe.assert_not_called()

        ev_bad = PortfolioService(storage=malformed_storage).get_valuation_evidence(accounts=["lx"])
        assert ev_bad["error_code"] == "PM_SERVICE_UNAVAILABLE"

    # Legitimate empty discovery still succeeds as empty overview when no default_account is set.
    empty_storage = SimpleNamespace(
        list_account_sources=Mock(return_value=AccountSourcesDiscovery(sources={"holdings": []}, warnings=[]))
    )
    empty_overview = AccountService(
        storage=empty_storage,
        default_account=None,
        full_report_func=report_probe,
    ).multi_account_overview()
    assert empty_overview["success"] is True
    assert empty_overview["status"] == "empty"
    report_probe.assert_not_called()


def test_nav_maintenance_calls_top_level_protocol_without_penetrating_sub_repos(tmp_path, monkeypatch):
    """Finding 11: maintenance read, preview, execute, CAS conflict, and rollback use top-level protocol."""
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    _forbid_feishu_client(monkeypatch)

    nav = NAVHistory(
        record_id="nav_1",
        account="lx",
        date=date(2026, 7, 26),
        total_value=150.0,
        cash_value=100.0,
        stock_value=50.0,
        shares=150.0,
        nav=1.0,
    )
    before_row = common.FreshNavRow(
        nav,
        {k: common.FieldState.valued(getattr(nav, k)) for k in cash_restatement.FIELDS},
    )
    adjusted, _ = cash_restatement.cash_target(before_row, 100, ".86384")
    live_state = {"row": before_row}

    class _PoisonRepo:
        def read_nav_maintenance_rows(self, *_a, **_kw):
            raise AssertionError("must not penetrate nav_history sub-repo")

        def patch_nav_maintenance_fields(self, *_a, **_kw):
            raise AssertionError("must not penetrate nav_history sub-repo")

        def patch_nav_cash_restatement(self, *_a, **_kw):
            raise AssertionError("must not penetrate nav_history sub-repo")

        def list_holding_snapshots_raw_since(self, *_a, **_kw):
            raise AssertionError("must not penetrate snapshots sub-repo")

    class _DualLayerStorage:
        backend_name = "sqlite"
        nav_history = _PoisonRepo()
        snapshots = _PoisonRepo()

        def __init__(self):
            self.restatement_calls = 0
            self.patch_calls = 0

        def list_holding_snapshots_raw_since(self, *, account: str, start_as_of: str):
            return [
                {"record_id": "snap_1", "account": account, "as_of": "2026-07-26", "asset_id": "CNY-MMF"}
            ]

        def read_nav_maintenance_rows(self, account: str):
            assert account == "lx"
            return [{"nav": live_state["row"].nav, "field_states": dict(live_state["row"].field_states)}]

        def patch_nav_maintenance_fields(self, record_id: str, field_states, dry_run: bool = False):
            self.patch_calls += 1
            return {"record_id": record_id, "dry_run": dry_run, "fields": dict(field_states)}

        def patch_nav_cash_restatement(self, *, account: str, record_id: str, expected, target):
            self.restatement_calls += 1
            assert account == "lx" and record_id == "nav_1"
            cur = live_state["row"]
            new_states = {k: common.FieldState.from_envelope(v) for k, v in target.items()}
            updates = {k: st.value for k, st in new_states.items() if st.state == "value"}
            live_state["row"] = common.FreshNavRow(cur.nav.model_copy(update=updates), new_states)
            return {"record_id": record_id}

    dual = _DualLayerStorage()
    monkeypatch.setattr(repair_context, "create_storage", lambda: dual)
    monkeypatch.setattr(cash_restatement, "verify_calculation", lambda *_: None)

    ctx = repair_context.create_nav_repair_context(account="lx")
    assert [s["record_id"] for s in cash_restatement.snapshots(ctx, "2026-07-20")] == ["snap_1"]

    fresh_rows = common.read_fresh_nav_rows(ctx)
    assert len(fresh_rows) == 1 and fresh_rows[0].record_id == "nav_1"

    preview = common.restricted_patch(
        ctx,
        record_id="nav_1",
        states={"nav": common.FieldState.valued(1.01)},
        dry_run=True,
    )
    assert preview["dry_run"] is True and dual.patch_calls == 1

    target = {
        "record_id": "nav_1",
        "date": "2026-07-26",
        "before": cash_restatement.states(before_row),
        "after": cash_restatement.states(adjusted),
    }
    plan = {"targets": [target], "before_series": cash_restatement.series([before_row])}
    journal = tmp_path / "restatement.journal.jsonl"

    cash_restatement.execute(ctx, plan, journal, rollback=False)
    assert dual.restatement_calls == 1
    assert cash_restatement.states(live_state["row"]) == target["after"]

    cash_restatement.execute(ctx, plan, journal, rollback=True)
    assert dual.restatement_calls == 2
    assert cash_restatement.states(live_state["row"]) == target["before"]

    # Concurrent edit causes CAS conflict before calling top-level patcher again.
    live_state["row"] = common.FreshNavRow(
        nav.model_copy(update={"stock_value": 51.0}),
        {**before_row.field_states, "stock_value": common.FieldState.valued(51.0)},
    )
    with pytest.raises(ValueError, match="CAS conflict"):
        cash_restatement.execute(ctx, plan, journal, rollback=False)
    assert dual.restatement_calls == 2


def test_reconciliation_and_preflight_propagate_backend_source(tmp_path, monkeypatch):
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    _forbid_feishu_client(monkeypatch)

    now_utc = datetime.now(timezone.utc)
    raw = RawHoldingRecord(
        record_id="rec_1",
        raw_fields={
            "account": "lx",
            "broker": "IBKR",
            "asset_id": "CNY-CASH",
            "asset_name": "人民币现金",
            "asset_type": "cash",
            "quantity": 100.0,
            "currency": "CNY",
            "asset_class": AssetClass.CASH.value,
            "industry": Industry.CASH.value,
        },
        source="sqlite",
        fetched_at=now_utc,
    )
    fake_storage = _FakeNonFeishuStorage(raw_holdings=[raw])
    reconciler = HoldingsReconciliationService(storage=fake_storage)
    evaluation = reconciler.evaluate(account="lx")
    assert evaluation.source == "sqlite"
    assert reconciler.reconcile_payload(evaluation)["source"] == "sqlite"

    workflow = SimpleNamespace(
        _read_complete_holdings=lambda *, account: [raw],
        plan_evaluation=lambda ev, trigger: {
            "case_keys": [],
            "blocking_case_keys": [],
            "cases": [],
            "actions": [],
            "trigger": trigger,
        },
        apply_outage_manual_confirmations=lambda plan, ev: plan,
    )
    preflight = HoldingsNavPreflightService(
        storage=fake_storage,
        reconciliation=reconciler,
        workflow=workflow,
        lock_factory=lambda _k: nullcontext(),
    )
    res = preflight.prepare_account(
        account="lx",
        dry_run=True,
        confirm=False,
        trigger={"source": "test"},
        project_futu_dry_run=False,
    )
    assert res["holdings_snapshot"]["source_mode"] == "sqlite"
    assert res["validation"]["source"] == "sqlite"

    monkeypatch.setattr(preflight, "_project_futu_plan", lambda recs, **_kw: recs)
    projected = preflight.prepare_account(
        account="lx",
        dry_run=True,
        confirm=False,
        trigger={"source": "test"},
        futu_sync_result={"success": True, "dry_run": True},
        project_futu_dry_run=True,
    )
    assert projected["holdings_snapshot"]["source_mode"] == "projected_futu_dry_run"


def test_process_lock_uses_sqlite_db_path_when_backend_is_sqlite(tmp_path, monkeypatch):
    db_path = tmp_path / "custom.sqlite3"
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        f"storage:\n  backend: sqlite\n  sqlite:\n    path: {db_path}\n",
    )
    _forbid_feishu_client(monkeypatch)

    seen_keys: list[str] = []

    def fake_lock(key: str, **_kw):
        seen_keys.append(key)
        return nullcontext()

    with holdings_observation_lock(lock_factory=fake_lock):
        pass

    expected_digest = hashlib.sha256(str(db_path.resolve()).encode("utf-8")).hexdigest()
    assert seen_keys == [f"holdings-observation:sqlite:{expected_digest}"]
    assert seen_keys[0] == sqlite_holdings_observation_lock_key(db_path)


@pytest.mark.parametrize("inject_client", [False, True])
@pytest.mark.parametrize("apply_flag", [False, True])
def test_migrate_schema_unconditionally_rejects_sqlite_even_with_injected_client(
    tmp_path, monkeypatch, inject_client, apply_flag
):
    """Finding 02: migrate_cash_flow_effect_fields rejects sqlite regardless of injected client."""
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    _forbid_feishu_client(monkeypatch)

    injected = Mock()
    with pytest.raises(FeishuBackendRequiredError) as exc:
        migrate_schema.migrate_cash_flow_effect_fields(
            apply=apply_flag,
            confirm=apply_flag,
            client=injected if inject_client else None,
        )
    assert exc.value.code == "FEISHU_BACKEND_REQUIRED"
    injected._get_table_config.assert_not_called()
    injected._request.assert_not_called()


def test_feishu_only_entrypoints_and_cli_commands_reject_sqlite_before_storage_creation(tmp_path, monkeypatch):
    """Finding 07: CLI commands and services fail with FEISHU_BACKEND_REQUIRED before constructing storage."""
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    _forbid_feishu_client(monkeypatch)
    monkeypatch.setattr(
        "src.storage.create_storage",
        lambda **_kw: pytest.fail("storage must not be constructed for Feishu-only commands"),
    )

    with pytest.raises(FeishuBackendRequiredError) as exc_monitor:
        HoldingChangeMonitorService()
    assert exc_monitor.value.code == "FEISHU_BACKEND_REQUIRED"

    with pytest.raises(FeishuBackendRequiredError) as exc_inbox:
        HoldingEventInboxService(storage=object())
    assert exc_inbox.value.code == "FEISHU_BACKEND_REQUIRED"

    with pytest.raises(FeishuBackendRequiredError):
        HoldingsEventTarget.from_config()

    with pytest.raises(FeishuBackendRequiredError):
        CashFlowEventTarget.from_config()

    with pytest.raises(FeishuBackendRequiredError):
        migrate_schema.run_schema_check()

    cli_cases = [
        lambda: pm.cmd_holdings_changes(SimpleNamespace(changes_cmd="status", json=True)),
        lambda: pm.cmd_holdings_changes(
            SimpleNamespace(changes_cmd="init", apply=False, confirm=False, rebuild=False, json=True)
        ),
        lambda: pm.cmd_holdings_changes(
            SimpleNamespace(changes_cmd="scan", apply=False, confirm=False, json=True)
        ),
        lambda: pm.cmd_holdings_events_status(SimpleNamespace(json=True)),
        lambda: pm.cmd_holdings_events_subscribe(SimpleNamespace(confirm=True, json=True)),
        lambda: pm.cmd_holdings_events_listen(SimpleNamespace(confirm=True, poll_seconds=1, limit=10)),
        lambda: pm.cmd_events_status(SimpleNamespace(json=True)),
        lambda: pm.cmd_events_subscribe(SimpleNamespace(confirm=True, json=True)),
        lambda: pm.cmd_events_listen(SimpleNamespace(confirm=True, poll_seconds=1, limit=10)),
    ]
    for invoke in cli_cases:
        with pytest.raises(FeishuBackendRequiredError) as exc:
            invoke()
        assert exc.value.code == "FEISHU_BACKEND_REQUIRED"


def test_disabled_feishu_notifications_skip_all_outbound_dispatchers(tmp_path, monkeypatch):
    """Finding 03: disabling notifications.feishu.enabled skips real dispatch without sending."""
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: feishu\n"
            "notifications:\n  feishu:\n    enabled: false\n"
            "feishu:\n  agent:\n    app_id: cli_id\n    app_secret: sec\n    open_id: ou_user\n"
        ),
    )

    send_client = Mock()
    sender_factory = Mock(return_value=send_client)

    # 1. PortfolioService.sync_futu_holdings skips even with a real (non-dry-run) sync & injected sender
    injected_futu_receipt = Mock()
    service = PortfolioService(
        storage=_FakeNonFeishuStorage(),
        futu_receipt_service=injected_futu_receipt,
        nav_receipt_service=Mock(),
    )
    monkeypatch.setattr(
        service,
        "_run_futu_holdings_sync",
        lambda **_kw: {"success": True, "dry_run": False, "account": "lx"},
    )
    sync_out = service.sync_futu_holdings(account="lx", dry_run=False, confirm=True)
    assert sync_out["success"] is True
    assert sync_out["receipt"]["status"] == "skipped"
    assert sync_out["receipt"]["reason"] == "notifications_disabled"
    injected_futu_receipt.send.assert_not_called()

    # 2. Direct receipt services skip without invoking client_factory or send_post_message
    for direct_res in (
        FutuSyncReceiptService(
            app_id="cli_id", app_secret="sec", open_id="ou_user", client_factory=sender_factory
        ).send({"success": True, "dry_run": False, "account": "lx"}),
        NavHistoryReceiptService(
            app_id="cli_id", app_secret="sec", open_id="ou_user", client_factory=sender_factory
        ).send({"success": True, "dry_run": False, "run_id": "r1"}),
        CashFlowReceiptService(
            app_id="cli_id", app_secret="sec", open_id="ou_user", client_factory=sender_factory
        ).send("cash_flow_attention_required", {}),
        HoldingsReceiptService(
            app_id="cli_id", app_secret="sec", open_id="ou_user", client_factory=sender_factory
        ).send("holding_case_discovered", {}),
    ):
        assert direct_res["status"] == "skipped"
        assert direct_res["reason"] == "notifications_disabled"
    sender_factory.assert_not_called()
    send_client.send_post_message.assert_not_called()
    # 3. Outbox dispatchers skip without claiming or sending
    op_store = OperationStateStore(tmp_path / "op.sqlite3")
    assert NavReceiptOutboxService(store=op_store, sender=Mock()).dispatch_pending()["status"] == "skipped"
    assert OperationReceiptOutboxService(store=op_store).dispatch_pending()["status"] == "skipped"
    effect_store = CashFlowEffectStore.initialize(
        db_path=tmp_path / "effects.sqlite3", cutover_date="2026-10-01"
    )
    assert CashFlowEffectReceiptService(store=effect_store, client_factory=sender_factory).dispatch_pending()["status"] == "skipped"


def test_config_inspect_doctor_consistency_and_lynx_bind_validation(tmp_path, monkeypatch):
    """Findings 08 & 09: inspect/doctor agreement, open_id selection, and strict Lynx host/port."""
    # Scenario 1: sqlite + unset notifications -> both inspect and doctor report False, zero Feishu issues
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    _forbid_feishu_client(monkeypatch)
    inspected = config.inspect_config(keys=["storage.backend", "notifications.feishu.enabled"])
    doctor = config.validate_deploy_config()
    assert inspected["values"]["notifications.feishu.enabled"]["value"] is False
    assert doctor["notifications_feishu_enabled"] is False
    assert doctor["success"] is True and doctor["issues"] == []

    # Scenario 2: feishu + 4 tables + agent id/secret + explicit notifications: true + missing open_id
    feishu_base_yaml = (
        "storage:\n  backend: feishu\n"
        "feishu:\n"
        "  app_token: app_tok\n"
        "  agent:\n"
        "    app_id: cli_id\n"
        "    app_secret: cli_sec\n"
        "  tables:\n"
        "    holdings: tbl_h\n"
        "    nav_history: tbl_n\n"
        "    cash_flow: tbl_c\n"
        "    holdings_snapshot: tbl_s\n"
    )
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        feishu_base_yaml + "notifications:\n  feishu:\n    enabled: true\n",
    )
    res_explicit_on = config.validate_deploy_config()
    assert res_explicit_on["success"] is False
    assert {item["key"] for item in res_explicit_on["issues"]} == {"feishu.agent.open_id"}

    # Scenario 3: feishu + explicit notifications: false + require_secure_feishu=True -> no open_id required, listener required
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        feishu_base_yaml + "notifications:\n  feishu:\n    enabled: false\n",
    )
    res_explicit_off_sec = config.validate_deploy_config(require_secure_feishu=True)
    off_sec_keys = {item["key"] for item in res_explicit_off_sec["issues"]}
    assert "feishu.agent.open_id" not in off_sec_keys
    assert "feishu.listener.app_id" in off_sec_keys

    # Scenario 4: feishu + explicit notifications: false + zero Feishu creds -> STILL requires Feishu storage keys
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        "storage:\n  backend: feishu\nnotifications:\n  feishu:\n    enabled: false\n",
    )
    res_feishu_no_creds = config.validate_deploy_config()
    assert set(config.REQUIRED_DAILY_JOB_KEYS).issubset(
        {item["key"] for item in res_feishu_no_creds["issues"]}
    )

    # Finding 09: Lynx enabled bind_host / bind_port / CIDR validation
    for bad_yaml, expected_key in [
        ("storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n", "service.lynx_api.bind_host"),
        ("storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    bind_host: 0.0.0.0\n", "service.lynx_api.bind_host"),
        ("storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    bind_host: '::'\n", "service.lynx_api.bind_host"),
        ("storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    bind_host: 8.8.8.8\n", "service.lynx_api.bind_host"),
        ("storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    bind_host: 100.64.0.1\n    bind_port: nope\n", "service.lynx_api.bind_port"),
        ("storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    bind_host: 100.64.0.1\n    bind_port: 70000\n", "service.lynx_api.bind_port"),
        ("storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    bind_host: 100.64.0.1\n    allowed_cidrs:\n      - not-a-cidr\n", "service.lynx_api.allowed_cidrs"),
    ]:
        _clear_feishu_env(monkeypatch, tmp_path, bad_yaml)
        res_bad = config.validate_deploy_config()
        assert res_bad["success"] is False, bad_yaml
        assert any(item["key"] == expected_key for item in res_bad["issues"]), res_bad["issues"]

    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: sqlite\n"
            "service:\n  lynx_api:\n    enabled: true\n"
            "    bind_host: 100.64.0.1\n    bind_port: 8766\n"
            "    allowed_cidrs:\n      - 100.64.0.0/10\n"
        ),
    )
    res_good = config.validate_deploy_config()
    assert res_good["success"] is True, res_good["issues"]


def test_cash_flow_summary_service_isolates_relative_data_dir_and_executes_fx_lookup(tmp_path, monkeypatch):
    """Finding 12: relative data_dir='.' must NOT anchor to PM_DATA_DIR, and valid USD flow queries FX."""
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    _forbid_feishu_client(monkeypatch)

    global_dir = tmp_path / "global_live"
    global_dir.mkdir()
    monkeypatch.setenv("PM_DATA_DIR", str(global_dir))

    isolated_dir = tmp_path / "isolated_shadow"
    isolated_dir.mkdir()
    monkeypatch.chdir(isolated_dir)

    manual_record = RawCashFlowRecord(
        record_id="cf_usd_1",
        raw_fields={
            "flow_date": "2026-07-10",
            "account": "lx",
            "broker": "IBKR",
            "amount": "100.00",
            "currency": "USD",
        },
        source="sqlite",
    )
    facts, issues = ManualCashFlowFacts.validate(manual_record)
    assert issues == () and facts is not None

    valid_usd_cf = RawCashFlowRecord(
        record_id="cf_usd_1",
        raw_fields={
            "flow_date": "2026-07-10",
            "account": "lx",
            "broker": "IBKR",
            "amount": 100.0,
            "currency": "USD",
            "flow_type": "DEPOSIT",
            "exchange_rate": 7.2,
            "cny_amount": 720.0,
            "dedup_key": facts.expected_dedup_key,
            "source": "manual",
        },
        source="sqlite",
    )
    fake_storage = _FakeNonFeishuStorage(raw_cash_flows=[valid_usd_cf])

    # Pre-condition: neither isolated nor global operation DB exists yet.
    assert not (isolated_dir / "pm_operation_state.sqlite3").exists()
    assert not (global_dir / "pm_operation_state.sqlite3").exists()

    svc_dir = CashFlowSummaryService(fake_storage, data_dir=".")
    dataset = svc_dir.build_dataset(
        account="lx",
        nav_date=date(2026, 7, 26),
        run_id="isolated-rel-run",
        start_year=2026,
    )
    assert len(dataset.completed_rows) == 1
    assert any(b.reason_code == "fx_confirmation_missing" for b in dataset.blockers)
    assert (isolated_dir / "pm_operation_state.sqlite3").exists()
    assert not (global_dir / "pm_operation_state.sqlite3").exists()

    # Injected operation_state_store is actually queried for latest_fx_confirmation.
    counting_store = Mock()
    counting_store.latest_fx_confirmation.return_value = None
    svc_injected = CashFlowSummaryService(fake_storage, operation_state_store=counting_store)
    dataset2 = svc_injected.build_dataset(
        account="lx",
        nav_date=date(2026, 7, 26),
        run_id="isolated-injected-run",
        start_year=2026,
    )
    assert len(dataset2.completed_rows) == 1
    counting_store.latest_fx_confirmation.assert_called_once_with("cf_usd_1")


def test_pm_cli_cash_flow_duplicates_routes_directly_to_protocol(tmp_path, monkeypatch):
    _clear_feishu_env(monkeypatch, tmp_path, "storage:\n  backend: sqlite\n")
    _forbid_feishu_client(monkeypatch)

    fake_storage = _FakeNonFeishuStorage()
    monkeypatch.setattr("src.storage.create_storage", lambda **_kw: fake_storage)
    args = SimpleNamespace(no_service=True, account="lx", json=True)
    result = pm.cmd_cash_flow_duplicates(args)
    assert result == {
        "success": True,
        "account": "lx",
        "duplicate_groups": [],
        "backend": "sqlite",
    }


def test_blank_open_id_rejected_when_notifications_enabled_and_exempt_when_disabled(tmp_path, monkeypatch):
    """Finding 08: whitespace-only open_id/message keys must fail doctor whenever notifications are enabled."""
    feishu_base_yaml = (
        "storage:\n  backend: feishu\n"
        "feishu:\n"
        "  app_token: app_tok\n"
        "  agent:\n"
        "    app_id: cli_id\n"
        "    app_secret: cli_sec\n"
        "    open_id: '   '\n"
        "  tables:\n"
        "    holdings: tbl_h\n"
        "    nav_history: tbl_n\n"
        "    cash_flow: tbl_c\n"
        "    holdings_snapshot: tbl_s\n"
    )
    # 1. File whitespace open_id with feishu + explicit notifications: true -> rejected
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        feishu_base_yaml + "notifications:\n  feishu:\n    enabled: true\n",
    )
    res_file = config.validate_deploy_config()
    assert res_file["success"] is False
    assert {item["key"] for item in res_file["issues"]} == {"feishu.agent.open_id"}

    # 2. Env whitespace open_id -> rejected
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        feishu_base_yaml.replace("    open_id: '   '\n", "") + "notifications:\n  feishu:\n    enabled: true\n",
    )
    monkeypatch.setenv("FEISHU_AGENT_OPEN_ID", "   ")
    res_env = config.validate_deploy_config()
    assert res_env["success"] is False
    assert {item["key"] for item in res_env["issues"]} == {"feishu.agent.open_id"}

    # 3. Secure mode + Futu mode with whitespace open_id -> rejected
    res_secure = config.validate_deploy_config(require_secure_feishu=True)
    assert any(item["key"] == "feishu.agent.open_id" for item in res_secure["issues"])
    res_futu = config.validate_deploy_config(require_futu=True)
    assert any(item["key"] == "feishu.agent.open_id" for item in res_futu["issues"])

    # 4. SQLite backend + notifications: true + whitespace open_id -> rejected
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: sqlite\n"
            "notifications:\n  feishu:\n    enabled: true\n"
            "feishu:\n  agent:\n    app_id: cli_id\n    app_secret: cli_sec\n    open_id: '   '\n"
        ),
    )
    res_sqlite = config.validate_deploy_config()
    assert res_sqlite["success"] is False
    assert {item["key"] for item in res_sqlite["issues"]} == {"feishu.agent.open_id"}

    # 5. Disabled notifications exempt whitespace open_id on both backends (normal, secure, futu)
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        feishu_base_yaml + "notifications:\n  feishu:\n    enabled: false\n",
    )
    assert config.validate_deploy_config()["success"] is True
    assert not any(
        item["key"] == "feishu.agent.open_id"
        for item in config.validate_deploy_config(require_secure_feishu=True)["issues"]
    )
    assert not any(
        item["key"] == "feishu.agent.open_id"
        for item in config.validate_deploy_config(require_futu=True)["issues"]
    )

    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: sqlite\n"
            "notifications:\n  feishu:\n    enabled: false\n"
            "feishu:\n  agent:\n    open_id: '   '\n"
        ),
    )
    assert config.validate_deploy_config()["success"] is True


def test_lynx_bind_validation_rejects_broadcast_reserved_and_abnormal_ports_without_raising(
    tmp_path, monkeypatch, capsys
):
    """Finding 09: reject broadcast/doc/reserved IPs; malformed ports become structured issues, not ValueError."""
    import json

    for bad_host in (
        "255.255.255.255",
        "192.0.2.1",
        "198.51.100.1",
        "203.0.113.1",
        "169.254.1.1",
        "224.0.0.1",
        "240.0.0.1",
        "0.0.0.0",
        "8.8.8.8",
        "::",
        "2001:db8::1",
        "fe80::1",
        "ff02::1",
        "2001:4860:4860::8888",
    ):
        _clear_feishu_env(
            monkeypatch,
            tmp_path,
            (
                "storage:\n  backend: sqlite\n"
                "service:\n  lynx_api:\n    enabled: true\n"
                f"    bind_host: '{bad_host}'\n"
                "    bind_port: 8766\n"
            ),
        )
        res = config.validate_deploy_config()
        assert res["success"] is False, bad_host
        assert any(item["key"] == "service.lynx_api.bind_host" for item in res["issues"]), (bad_host, res["issues"])

    for good_host in (
        "127.0.0.1",
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.10",
        "100.64.0.1",
        "::1",
        "fd7a:115c:a1e0::1",
        "fc00::1",
    ):
        _clear_feishu_env(
            monkeypatch,
            tmp_path,
            (
                "storage:\n  backend: sqlite\n"
                "service:\n  lynx_api:\n    enabled: true\n"
                f"    bind_host: '{good_host}'\n"
                "    bind_port: 8766\n"
            ),
        )
        res = config.validate_deploy_config()
        assert res["success"] is True, (good_host, res["issues"])

    # Abnormal ports (unicode superscript '²', >4300-digit string, whitespace, out-of-range) never raise ValueError.
    for bad_port_env in ("²", "9" * 5000, "0" * 5000 + "80", "   ", "-1", "0", "65536", "8766.5"):
        _clear_feishu_env(
            monkeypatch,
            tmp_path,
            (
                "storage:\n  backend: sqlite\n"
                "service:\n  lynx_api:\n    enabled: true\n"
                "    bind_host: 100.64.0.1\n"
            ),
        )
        monkeypatch.setenv("PM_LYNX_API_BIND_PORT", bad_port_env)
        res = config.validate_deploy_config()
        assert res["success"] is False, repr(bad_port_env[:16])
        assert any(item["key"] == "service.lynx_api.bind_port" for item in res["issues"])

    # CLI `pm config doctor --json` outputs valid JSON and exits 1 (not crashing with traceback).
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: sqlite\n"
            "service:\n  lynx_api:\n    enabled: true\n"
            "    bind_host: 100.64.0.1\n"
        ),
    )
    monkeypatch.setenv("PM_LYNX_API_BIND_PORT", "²")
    capsys.readouterr()
    exit_code = pm.main(["config", "doctor", "--json"])
    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is False
    assert any(item["key"] == "service.lynx_api.bind_port" for item in payload["issues"])


@pytest.mark.parametrize("backend", ["feishu", "sqlite"])
def test_invalid_notifications_env_never_reopens_disabled_notifications(tmp_path, monkeypatch, backend):
    """Finding 14: invalid boolean env like 'flase' fails inspect/doctor and blocks sending without losing sync result."""
    feishu_yaml = (
        f"storage:\n  backend: {backend}\n"
        "notifications:\n  feishu:\n    enabled: false\n"
        "feishu:\n"
        "  app_token: app_tok\n"
        "  agent:\n"
        "    app_id: cli_id\n"
        "    app_secret: cli_sec\n"
        "    open_id: ou_user\n"
        "  tables:\n"
        "    holdings: tbl_h\n"
        "    nav_history: tbl_n\n"
        "    cash_flow: tbl_c\n"
        "    holdings_snapshot: tbl_s\n"
    )
    _clear_feishu_env(monkeypatch, tmp_path, feishu_yaml)
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "flase")

    with pytest.raises(ValueError, match="notifications.feishu.enabled"):
        config.feishu_notifications_enabled()

    inspected = config.inspect_config(keys=["storage.backend", "notifications.feishu.enabled"])
    assert inspected["success"] is False
    assert any(item["key"] == "notifications.feishu.enabled" for item in inspected["issues"])
    assert inspected["values"]["notifications.feishu.enabled"]["source"] == "error"

    doctor = config.validate_deploy_config()
    assert doctor["success"] is False
    assert doctor["notifications_feishu_enabled"] is None
    assert any(item["key"] == "notifications.feishu.enabled" for item in doctor["issues"])

    send_client = Mock()
    sender_factory = Mock(return_value=send_client)

    # PortfolioService.sync_futu_holdings preserves completed sync result and refuses to send.
    service = PortfolioService(
        storage=_FakeNonFeishuStorage(),
        futu_receipt_service=FutuSyncReceiptService(
            app_id="cli_id", app_secret="cli_sec", open_id="ou_user", client_factory=sender_factory
        ),
        nav_receipt_service=NavHistoryReceiptService(
            app_id="cli_id", app_secret="cli_sec", open_id="ou_user", client_factory=sender_factory
        ),
    )
    monkeypatch.setattr(
        service,
        "_run_futu_holdings_sync",
        lambda **_kw: {"success": True, "dry_run": False, "account": "lx"},
    )
    sync_out = service.sync_futu_holdings(account="lx", dry_run=False, confirm=True)
    assert sync_out["success"] is True
    assert sync_out["receipt"]["success"] is False
    assert sync_out["receipt"]["status"] == "failed"
    assert "notifications.feishu.enabled" in sync_out["receipt"]["error"]

    monkeypatch.setattr(
        service,
        "run_daily_nav_job",
        lambda **_kw: {"success": True, "dry_run": False, "run_id": "r-nav-invalid"},
    )
    nav_job_out = service.daily_nav_job(dry_run=False, confirm=True, run_id="r-nav-invalid")
    assert nav_job_out["success"] is True
    assert nav_job_out["receipt"]["success"] is False
    assert nav_job_out["receipt"]["status"] == "failed"
    assert "notifications.feishu.enabled" in nav_job_out["receipt"]["error"]

    # Direct senders refuse to send and report failed.
    for direct_res in (
        FutuSyncReceiptService(
            app_id="cli_id", app_secret="cli_sec", open_id="ou_user", client_factory=sender_factory
        ).send({"success": True, "dry_run": False, "account": "lx"}),
        NavHistoryReceiptService(
            app_id="cli_id", app_secret="cli_sec", open_id="ou_user", client_factory=sender_factory
        ).send({"success": True, "dry_run": False, "run_id": "r1"}),
        CashFlowReceiptService(
            app_id="cli_id", app_secret="cli_sec", open_id="ou_user", client_factory=sender_factory
        ).send("cash_flow_attention_required", {}),
        HoldingsReceiptService(
            app_id="cli_id", app_secret="cli_sec", open_id="ou_user", client_factory=sender_factory
        ).send("holding_case_discovered", {}),
    ):
        assert direct_res["success"] is False
        assert direct_res["status"] == "failed"
        assert "notifications.feishu.enabled" in direct_res["error"]

    # Outbox dispatchers refuse to claim or send and report failed.
    op_store = OperationStateStore(tmp_path / f"op_{backend}.sqlite3")
    op_store.enqueue_nav_receipt(receipt_key="nav:queued", payload={"run_id": "queued", "dry_run": False})
    nav_out = NavReceiptOutboxService(store=op_store, sender=Mock()).dispatch_pending()
    assert nav_out["success"] is False
    assert nav_out["status"] == "failed"
    assert nav_out["attempted"] == 0
    assert op_store.get_nav_receipt("nav:queued")["status"] == "pending"

    op_out = OperationReceiptOutboxService(store=op_store).dispatch_pending()
    assert op_out["success"] is False
    assert op_out["status"] == "failed"

    effect_store = CashFlowEffectStore.initialize(
        db_path=tmp_path / f"effects_{backend}.sqlite3", cutover_date="2026-10-01"
    )
    eff_out = CashFlowEffectReceiptService(store=effect_store, client_factory=sender_factory).dispatch_pending()
    assert eff_out["success"] is False
    assert eff_out["status"] == "failed"

    sender_factory.assert_not_called()
    send_client.send_post_message.assert_not_called()
    # Whitespace-only env also fails closed; valid aliases still work.
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "   ")
    with pytest.raises(ValueError, match="notifications.feishu.enabled"):
        config.feishu_notifications_enabled()

    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "no")
    assert config.feishu_notifications_enabled() is False
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "YES")
    assert config.feishu_notifications_enabled() is True


def test_disabled_notifications_preserve_existing_nav_unknown_visibility_and_cli_exit_code(
    tmp_path, monkeypatch, capsys
):
    """Finding 15: disabling notifications must not hide existing NAV unknown receipts or exit 0."""
    import json

    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: feishu\n"
            "notifications:\n  feishu:\n    enabled: false\n"
        ),
    )
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path))

    op_store = OperationStateStore(tmp_path / "pm_operation_state.sqlite3")
    sender = Mock()
    sender.send.return_value = {
        "success": True,
        "status": "sent",
        "delivery_state": "accepted",
        "message_id": "m1",
    }

    # 1. Empty queue while disabled -> success=True, unknown=0, attempted=0
    empty_res = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending()
    assert empty_res["success"] is True
    assert empty_res["status"] == "skipped"
    assert empty_res["reason"] == "notifications_disabled"
    assert empty_res["attempted"] == 0
    assert empty_res["unknown"] == 0
    assert empty_res["unknown_receipt_keys"] == []

    # 2. Seed one unknown receipt ('nav:test') and one queued receipt ('nav:queued')
    op_store.enqueue_nav_receipt(receipt_key="nav:test", payload={"run_id": "test", "dry_run": False})
    claimed = op_store.claim_due_nav_receipts(limit=1, receipt_key="nav:test", claim_id="c1")
    assert len(claimed) == 1
    op_store.start_nav_receipt_send("nav:test", claim_id="c1")
    op_store.mark_nav_receipt("nav:test", claim_id="c1", success=False, unknown=True, error="timeout")

    op_store.enqueue_nav_receipt(receipt_key="nav:queued", payload={"run_id": "queued", "dry_run": False})

    # While disabled: zero claims, zero sends, but reports existing unknown and success=False
    disabled_res = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending()
    assert disabled_res["success"] is False
    assert disabled_res["status"] == "skipped"
    assert disabled_res["reason"] == "notifications_disabled"
    assert disabled_res["attempted"] == 0
    assert disabled_res["unknown"] == 1
    assert disabled_res["unknown_receipt_keys"] == ["nav:test"]
    assert op_store.get_nav_receipt("nav:queued")["status"] == "pending"
    sender.send.assert_not_called()

    # Key filter respected while disabled
    other_res = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending(receipt_key="nav:other")
    assert other_res["success"] is True
    assert other_res["unknown"] == 0
    assert other_res["unknown_receipt_keys"] == []

    target_res = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending(receipt_key="nav:test")
    assert target_res["success"] is False
    assert target_res["unknown"] == 1
    assert target_res["unknown_receipt_keys"] == ["nav:test"]

    # CLI `pm receipts dispatch --confirm --json` exits 1 (not 0) when disabled with existing unknown
    capsys.readouterr()
    exit_code = pm.main(["receipts", "dispatch", "--confirm", "--json"])
    assert exit_code == 1
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["success"] is False
    nav_branch = cli_payload["branches"]["nav"]
    assert nav_branch["success"] is False
    assert nav_branch["attempted"] == 0
    assert nav_branch["unknown"] == 1
    assert nav_branch["unknown_receipt_keys"] == ["nav:test"]
    assert op_store.get_nav_receipt("nav:queued")["status"] == "pending"

    # 3. Re-enable notifications: unknown is still reported without replay, queued can now send
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "true")
    re_unknown = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending(receipt_key="nav:test")
    assert re_unknown["success"] is False
    assert re_unknown["attempted"] == 0
    assert re_unknown["unknown"] == 1
    assert re_unknown["unknown_receipt_keys"] == ["nav:test"]
    sender.send.assert_not_called()

    re_queued = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending(receipt_key="nav:queued")
    assert re_queued["success"] is True
    assert re_queued["attempted"] == 1
    assert re_queued["sent"] == 1
    assert sender.send.call_count == 1
    assert op_store.get_nav_receipt("nav:queued")["status"] == "sent"


def test_non_string_yaml_message_keys_rejected_consistently_by_doctor_and_senders(
    tmp_path, monkeypatch, capsys
):
    """Finding 16: non-string YAML message values (false, 0, [], {}, true, 123) fail doctor and senders alike."""
    import json

    def _yaml_with(open_id_literal: str, *, notifications_enabled: bool = True, backend: str = "feishu") -> str:
        return (
            "account: lx\n"
            f"storage:\n  backend: {backend}\n"
            f"notifications:\n  feishu:\n    enabled: {'true' if notifications_enabled else 'false'}\n"
            "feishu:\n"
            "  app_token: app_tok\n"
            "  agent:\n"
            "    app_id: cli_id\n"
            "    app_secret: cli_sec\n"
            f"    open_id: {open_id_literal}\n"
            "  listener:\n"
            "    app_id: cli_listener\n"
            "    app_secret: sec_listener\n"
            "  tables:\n"
            "    holdings: tbl_h\n"
            "    nav_history: tbl_n\n"
            "    cash_flow: tbl_c\n"
            "    holdings_snapshot: tbl_s\n"
            "futu:\n"
            "  profiles:\n"
            "    lx:\n"
            "      host: 127.0.0.1\n"
            "      port: 11111\n"
            "      acc_id: 123456\n"
            "      trd_env: REAL\n"
            "      trd_market: HK\n"
        )

    for bad_yaml_val in ("false", "true", "0", "123", "[]", "{}"):
        _clear_feishu_env(monkeypatch, tmp_path, _yaml_with(bad_yaml_val, notifications_enabled=True))
        normal = config.validate_deploy_config()
        assert normal["success"] is False, bad_yaml_val
        assert {item["key"] for item in normal["issues"]} == {"feishu.agent.open_id"}, bad_yaml_val

        secure = config.validate_deploy_config(require_secure_feishu=True)
        assert any(item["key"] == "feishu.agent.open_id" for item in secure["issues"]), bad_yaml_val

        futu_doc = config.validate_deploy_config(require_futu=True)
        assert futu_doc["success"] is False, bad_yaml_val
        assert any(item["key"] == "feishu.agent.open_id" for item in futu_doc["issues"]), bad_yaml_val

        capsys.readouterr()
        exit_code = pm.main(["config", "doctor", "--require-futu", "--json"])
        assert exit_code == 1, bad_yaml_val
        payload = json.loads(capsys.readouterr().out)
        assert any(item["key"] == "feishu.agent.open_id" for item in payload["issues"]), bad_yaml_val

        client_factory = Mock()
        futu_res = FutuSyncReceiptService(client_factory=client_factory).send(
            {"success": True, "dry_run": False, "account": "lx"}
        )
        assert futu_res["success"] is False, bad_yaml_val
        assert futu_res["status"] == "failed", bad_yaml_val
        assert "feishu.agent.open_id" in futu_res["error"], bad_yaml_val

        nav_res = NavHistoryReceiptService(client_factory=client_factory).send(
            {"success": True, "dry_run": False, "run_id": "r1"}
        )
        assert nav_res["success"] is False, bad_yaml_val
        assert "feishu.agent.open_id" in nav_res["error"], bad_yaml_val
        client_factory.assert_not_called()

    # SQLite backend with notifications enabled also rejects non-string message keys
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: sqlite\n"
            "notifications:\n  feishu:\n    enabled: true\n"
            "feishu:\n  agent:\n    app_id: false\n    app_secret: 0\n    open_id: []\n"
        ),
    )
    sqlite_bad = config.validate_deploy_config()
    assert sqlite_bad["success"] is False
    assert {item["key"] for item in sqlite_bad["issues"]} == {
        "feishu.agent.app_id",
        "feishu.agent.app_secret",
        "feishu.agent.open_id",
    }

    # Valid string open_id passes normal, Futu doctor, and sender
    _clear_feishu_env(monkeypatch, tmp_path, _yaml_with("'ou_valid_user'", notifications_enabled=True))
    assert config.validate_deploy_config()["success"] is True
    assert config.validate_deploy_config(require_futu=True)["success"] is True
    ok_client = Mock()
    ok_client.send_post_message.return_value = {"message_id": "om_ok"}
    ok_factory = Mock(return_value=ok_client)
    ok_res = FutuSyncReceiptService(client_factory=ok_factory).send(
        {"success": True, "dry_run": False, "account": "lx"}
    )
    assert ok_res["success"] is True
    assert ok_res["status"] == "sent"
    assert ok_factory.call_count == 1

    # Disabled notifications exempt non-string open_id while still requiring Feishu storage credentials
    _clear_feishu_env(monkeypatch, tmp_path, _yaml_with("false", notifications_enabled=False))
    assert config.validate_deploy_config()["success"] is True
    assert not any(
        item["key"] == "feishu.agent.open_id"
        for item in config.validate_deploy_config(require_secure_feishu=True)["issues"]
    )
    assert config.validate_deploy_config(require_futu=True)["success"] is True

    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: feishu\n"
            "notifications:\n  feishu:\n    enabled: false\n"
            "feishu:\n  app_token: app_tok\n  agent:\n    open_id: false\n"
        ),
    )
    missing_storage = config.validate_deploy_config()
    assert missing_storage["success"] is False
    missing_keys = {item["key"] for item in missing_storage["issues"]}
    assert {"feishu.agent.app_id", "feishu.agent.app_secret"}.issubset(missing_keys)
    assert "feishu.agent.open_id" not in missing_keys


def test_disabled_notifications_report_expired_and_null_lease_sending_without_mutating_db(
    tmp_path, monkeypatch, capsys
):
    """Finding 17: read-only summary reports expired/null-lease sending when disabled and fails CLI exit."""
    import json

    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: feishu\n"
            "notifications:\n  feishu:\n    enabled: false\n"
        ),
    )
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(tmp_path / "missing_effects.sqlite3"))

    clock = [datetime(2026, 8, 16, 10, 0, 0)]
    db_path = tmp_path / "pm_operation_state.sqlite3"
    op_store = OperationStateStore(db_path, now_factory=lambda: clock[0])
    sender = Mock()
    sender.send.return_value = {
        "success": True,
        "status": "sent",
        "delivery_state": "accepted",
        "message_id": "m_sent",
    }

    # Seed nav:a into sending (crash before mark_nav_receipt), plus a pending nav:queued
    op_store.enqueue_nav_receipt(receipt_key="nav:a", payload={"run_id": "a", "dry_run": False})
    claimed = op_store.claim_due_nav_receipts(limit=1, receipt_key="nav:a", claim_id="c1")
    assert [row["receipt_key"] for row in claimed] == ["nav:a"]
    op_store.start_nav_receipt_send("nav:a", claim_id="c1")
    op_store.enqueue_nav_receipt(receipt_key="nav:queued", payload={"run_id": "queued", "dry_run": False})

    # Make pm CLI construct OperationStateStore with our controlled clock
    orig_store_cls = OperationStateStore
    monkeypatch.setattr(
        "src.app.nav_receipt_outbox_service.OperationStateStore",
        lambda *a, **kw: orig_store_cls(db_path, now_factory=lambda: clock[0]),
    )
    monkeypatch.setattr(
        "src.app.operation_receipt_outbox_service.OperationStateStore",
        lambda *a, **kw: orig_store_cls(db_path, now_factory=lambda: clock[0]),
    )

    # 1. Minute 4 (lease NOT expired): in-flight sending is NOT unknown -> success=True, CLI exit 0
    clock[0] = datetime(2026, 8, 16, 10, 4, 0)
    res_min4 = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending()
    assert res_min4["success"] is True
    assert res_min4["attempted"] == 0
    assert res_min4["unknown"] == 0
    assert res_min4["unknown_receipt_keys"] == []
    assert op_store.get_nav_receipt("nav:a")["status"] == "sending"

    capsys.readouterr()
    assert pm.main(["receipts", "dispatch", "--confirm", "--json"]) == 0
    out_min4 = json.loads(capsys.readouterr().out)
    assert out_min4["success"] is True
    assert out_min4["branches"]["nav"]["unknown"] == 0

    # 2. Minute 6 (lease expired): disabled dispatch reports unknown=1, does NOT mutate DB, CLI exits 1
    clock[0] = datetime(2026, 8, 16, 10, 6, 0)
    res_min6 = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending()
    assert res_min6["success"] is False
    assert res_min6["status"] == "skipped"
    assert res_min6["reason"] == "notifications_disabled"
    assert res_min6["attempted"] == 0
    assert res_min6["unknown"] == 1
    assert res_min6["unknown_receipt_keys"] == ["nav:a"]
    # DB untouched (read-only summary): still sending, pending untouched, zero sends
    assert op_store.get_nav_receipt("nav:a")["status"] == "sending"
    assert op_store.get_nav_receipt("nav:a")["claim_id"] == "c1"
    assert op_store.get_nav_receipt("nav:queued")["status"] == "pending"
    sender.send.assert_not_called()

    # Key filter respected for expired sending
    assert NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending(
        receipt_key="nav:other"
    )["unknown"] == 0
    target_min6 = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending(
        receipt_key="nav:a"
    )
    assert target_min6["success"] is False
    assert target_min6["unknown"] == 1
    assert target_min6["unknown_receipt_keys"] == ["nav:a"]

    capsys.readouterr()
    assert pm.main(["receipts", "dispatch", "--confirm", "--json"]) == 1
    out_min6 = json.loads(capsys.readouterr().out)
    assert out_min6["success"] is False
    assert out_min6["branches"]["nav"]["success"] is False
    assert out_min6["branches"]["nav"]["attempted"] == 0
    assert out_min6["branches"]["nav"]["unknown"] == 1
    assert out_min6["branches"]["nav"]["unknown_receipt_keys"] == ["nav:a"]
    assert op_store.get_nav_receipt("nav:a")["status"] == "sending"

    # 3. Null-lease sending row + limit truncation
    op_store.enqueue_nav_receipt(receipt_key="nav:null_lease", payload={"run_id": "null", "dry_run": False})
    with op_store._connect() as conn:
        conn.execute(
            "UPDATE nav_receipt_outbox SET status = 'sending', claimed_at = NULL WHERE receipt_key = 'nav:null_lease'"
        )
    res_lim1 = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending(limit=1)
    assert res_lim1["success"] is False
    assert res_lim1["unknown"] == 2
    assert len(res_lim1["unknown_receipt_keys"]) == 1
    assert res_lim1["unknown_receipt_keys"] == ["nav:a"]

    # 4. Invalid notification switch also includes expired sending in unknown summary
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "flase")
    res_invalid = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending()
    assert res_invalid["success"] is False
    assert res_invalid["status"] == "failed"
    assert res_invalid["unknown"] == 2
    assert set(res_invalid["unknown_receipt_keys"]) == {"nav:a", "nav:null_lease"}

    # 5. Re-enable notifications: expired/null-lease sending become unknown without replay; queued sends
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "true")
    re_res = NavReceiptOutboxService(store=op_store, sender=sender).dispatch_pending()
    assert re_res["success"] is False
    assert re_res["attempted"] == 1
    assert re_res["sent"] == 1
    assert re_res["unknown"] == 2
    assert set(re_res["unknown_receipt_keys"]) == {"nav:a", "nav:null_lease"}
    assert op_store.get_nav_receipt("nav:a")["status"] == "unknown"
    assert op_store.get_nav_receipt("nav:null_lease")["status"] == "unknown"
    assert op_store.get_nav_receipt("nav:queued")["status"] == "sent"
    assert sender.send.call_count == 1


def test_invalid_notifications_switch_keeps_dry_run_receipts_skipped_and_real_tasks_failed(
    tmp_path, monkeypatch
):
    """Finding 18: invalid notifications config keeps dry_run receipts skipped without reading creds or enqueueing."""
    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: feishu\n"
            "notifications:\n  feishu:\n    enabled: true\n"
            "feishu:\n  agent:\n    app_id: cli_id\n    app_secret: cli_sec\n    open_id: ou_user\n"
        ),
    )
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "flase")

    op_store = OperationStateStore(tmp_path / "op_dry_run.sqlite3")
    send_client = Mock()
    sender_factory = Mock(return_value=send_client)

    service = PortfolioService(
        storage=_FakeNonFeishuStorage(),
        operation_state_store=op_store,
        futu_receipt_service=FutuSyncReceiptService(
            app_id="cli_id", app_secret="cli_sec", open_id="ou_user", client_factory=sender_factory
        ),
        nav_receipt_service=NavHistoryReceiptService(
            app_id="cli_id", app_secret="cli_sec", open_id="ou_user", client_factory=sender_factory
        ),
    )

    # Dry-run Futu sync -> receipt skipped (reason='dry_run'), never failed
    monkeypatch.setattr(
        service,
        "_run_futu_holdings_sync",
        lambda **_kw: {"success": True, "dry_run": True, "account": "lx"},
    )
    futu_dry = service.sync_futu_holdings(account="lx", dry_run=True, confirm=False)
    assert futu_dry["success"] is True
    assert futu_dry["receipt"]["success"] is True
    assert futu_dry["receipt"]["status"] == "skipped"
    assert futu_dry["receipt"]["reason"] == "dry_run"

    # Dry-run Daily NAV job -> receipt skipped (reason='dry_run'), nothing enqueued to outbox
    monkeypatch.setattr(
        service,
        "run_daily_nav_job",
        lambda **_kw: {"success": True, "dry_run": True, "run_id": "r-dry-1"},
    )
    nav_dry = service.daily_nav_job(dry_run=True, confirm=False, run_id="r-dry-1")
    assert nav_dry["success"] is True
    assert nav_dry["receipt"]["success"] is True
    assert nav_dry["receipt"]["status"] == "skipped"
    assert nav_dry["receipt"]["reason"] == "dry_run"
    assert op_store.get_nav_receipt("nav:r-dry-1") is None

    # Real Futu sync & Daily NAV job with invalid switch -> receipt failed, no outbound send
    monkeypatch.setattr(
        service,
        "_run_futu_holdings_sync",
        lambda **_kw: {"success": True, "dry_run": False, "account": "lx"},
    )
    futu_real = service.sync_futu_holdings(account="lx", dry_run=False, confirm=True)
    assert futu_real["success"] is True
    assert futu_real["receipt"]["success"] is False
    assert futu_real["receipt"]["status"] == "failed"
    assert "notifications.feishu.enabled" in futu_real["receipt"]["error"]

    monkeypatch.setattr(
        service,
        "run_daily_nav_job",
        lambda **_kw: {"success": True, "dry_run": False, "run_id": "r-real-1"},
    )
    nav_real = service.daily_nav_job(dry_run=False, confirm=True, run_id="r-real-1")
    assert nav_real["success"] is True
    assert nav_real["receipt"]["success"] is False
    assert nav_real["receipt"]["status"] == "failed"
    assert "notifications.feishu.enabled" in nav_real["receipt"]["error"]
    assert op_store.get_nav_receipt("nav:r-real-1") is None

    sender_factory.assert_not_called()
    send_client.send_post_message.assert_not_called()


def test_disabled_notifications_still_reject_invalid_feishu_storage_and_listener_credentials(
    tmp_path, monkeypatch, capsys
):
    """Finding 19 + homologous credential checks: Feishu storage/listener/quality credentials reject non-strings/blanks."""
    import json
    import requests

    def _feishu_yaml(
        *,
        app_id: str = "cli_id",
        app_secret: str = "cli_sec",
        open_id: str | None = "ou_user",
        listener_app_id: str = "cli_listener",
        listener_app_secret: str = "sec_listener",
        quality_read_token: str = "tok_quality",
        notifications_enabled: bool = False,
        backend: str = "feishu",
    ) -> str:
        open_id_line = f"    open_id: {open_id}\n" if open_id is not None else ""
        return (
            "account: lx\n"
            f"storage:\n  backend: {backend}\n"
            f"notifications:\n  feishu:\n    enabled: {'true' if notifications_enabled else 'false'}\n"
            "feishu:\n"
            "  app_token: app_tok\n"
            "  agent:\n"
            f"    app_id: {app_id}\n"
            f"    app_secret: {app_secret}\n"
            f"{open_id_line}"
            "  listener:\n"
            f"    app_id: {listener_app_id}\n"
            f"    app_secret: {listener_app_secret}\n"
            "  tables:\n"
            "    holdings: tbl_h\n"
            "    nav_history: tbl_n\n"
            "    cash_flow: tbl_c\n"
            "    holdings_snapshot: tbl_s\n"
            "quality:\n"
            f"  read_token: {quality_read_token}\n"
            "  accounts:\n"
            "    - lx\n"
            "futu:\n"
            "  profiles:\n"
            "    lx:\n"
            "      host: 127.0.0.1\n"
            "      port: 11111\n"
            "      acc_id: 123456\n"
            "      trd_env: REAL\n"
            "      trd_market: HK\n"
        )

    http_post = Mock(side_effect=AssertionError("unexpected HTTP call"))
    monkeypatch.setattr(requests, "post", http_post)

    # All 8 falsy non-string YAML cases + blank/truthy non-strings for agent app_id / app_secret
    for field_name in ("app_id", "app_secret"):
        expected_key = f"feishu.agent.{field_name}"
        for bad_val in ("false", "0", "[]", "{}", "'   '", "true", "123"):
            kwargs = {field_name: bad_val}
            _clear_feishu_env(monkeypatch, tmp_path, _feishu_yaml(**kwargs))

            normal = config.validate_deploy_config()
            assert normal["success"] is False, (field_name, bad_val)
            assert {item["key"] for item in normal["issues"]} == {expected_key}, (field_name, bad_val)

            secure = config.validate_deploy_config(require_secure_feishu=True)
            assert any(item["key"] == expected_key for item in secure["issues"]), (field_name, bad_val)

            futu_doc = config.validate_deploy_config(require_futu=True)
            assert futu_doc["success"] is False, (field_name, bad_val)
            assert any(item["key"] == expected_key for item in futu_doc["issues"]), (field_name, bad_val)

            capsys.readouterr()
            exit_code = pm.main(["config", "doctor", "--require-futu", "--json"])
            assert exit_code == 1, (field_name, bad_val)
            payload = json.loads(capsys.readouterr().out)
            assert any(item["key"] == expected_key for item in payload["issues"]), (field_name, bad_val)

            if bad_val in ("false", "0", "[]", "{}"):
                client = FeishuClient()
                with pytest.raises(ValueError, match="app_id"):
                    client._get_tenant_token()
                http_post.assert_not_called()

    # Homologous credential checks: listener credentials in secure mode + quality.read_token
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir(mode=0o700)
    (cred_dir / "pm-feishu-agent-app-secret").write_text("sec_agent\n", encoding="utf-8")
    (cred_dir / "pm-feishu-listener-app-secret").write_text("sec_listener\n", encoding="utf-8")
    for p in (cred_dir / "pm-feishu-agent-app-secret", cred_dir / "pm-feishu-listener-app-secret"):
        p.chmod(0o600)

    def _secure_feishu_yaml(*, listener_app_id: str = "cli_listener", open_id: str | None = None) -> str:
        open_id_line = f"    open_id: {open_id}\n" if open_id is not None else ""
        return (
            "account: lx\n"
            "storage:\n  backend: feishu\n"
            "notifications:\n  feishu:\n    enabled: false\n"
            "feishu:\n"
            "  app_token: app_tok\n"
            "  agent:\n"
            "    app_id: cli_id\n"
            f"{open_id_line}"
            "  listener:\n"
            f"    app_id: {listener_app_id}\n"
            "  tables:\n"
            "    holdings: tbl_h\n"
            "    nav_history: tbl_n\n"
            "    cash_flow: tbl_c\n"
            "    holdings_snapshot: tbl_s\n"
        )

    for bad_val in ("false", "0", "[]", "{}", "'   '", "true", "123"):
        _clear_feishu_env(monkeypatch, tmp_path, _secure_feishu_yaml(listener_app_id=bad_val))
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
        secure = config.validate_deploy_config(require_secure_feishu=True)
        assert secure["success"] is False, bad_val
        assert {item["key"] for item in secure["issues"]} == {"feishu.listener.app_id"}, bad_val

    for bad_val in ("false", "0", "[]", "{}", "'   '", "true", "123"):
        _clear_feishu_env(monkeypatch, tmp_path, _feishu_yaml(quality_read_token=bad_val))
        qual = config.validate_deploy_config(require_quality=True)
        assert qual["success"] is False, bad_val
        assert any(item["key"] == "quality.read_token" for item in qual["issues"]), bad_val

    # Contrast controls: valid credentials + disabled notifications + missing open_id pass; SQLite stays exempt
    _clear_feishu_env(monkeypatch, tmp_path, _feishu_yaml(open_id=None, notifications_enabled=False))
    assert config.validate_deploy_config()["success"] is True
    assert config.validate_deploy_config(require_futu=True)["success"] is True
    assert config.validate_deploy_config(require_quality=True)["success"] is True

    _clear_feishu_env(monkeypatch, tmp_path, _secure_feishu_yaml(open_id=None))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    assert config.validate_deploy_config(require_secure_feishu=True)["success"] is True

    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        (
            "storage:\n  backend: sqlite\n"
            "notifications:\n  feishu:\n    enabled: false\n"
            "feishu:\n  agent:\n    app_id: false\n    app_secret: 0\n    open_id: []\n"
        ),
    )
    assert config.validate_deploy_config()["success"] is True


def test_disabled_and_invalid_notifications_recover_interrupted_cash_flow_effect_sends_under_lock(
    tmp_path, monkeypatch, capsys
):
    """Finding 20: cash-flow effect receipt dispatcher recovers interrupted sends under process lock even when disabled/invalid."""
    import json
    import threading
    import time

    from src.process_lock import process_lock

    def _seed_interrupted(store: CashFlowEffectStore, receipt_key: str, calls: list) -> None:
        store.enqueue_receipt(
            receipt_key=receipt_key,
            receipt_type="runtime_error",
            payload={"scope": "synthetic"},
        )

        class _Client:
            def __init__(self, *, app_id, app_secret):
                calls.append(("init", receipt_key, app_id))

            def send_post_message(self, *, open_id, markdown):
                calls.append(("send", receipt_key, open_id))
                return {"message_id": f"om_{receipt_key}"}

        monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "true")
        svc = CashFlowEffectReceiptService(
            store=store,
            app_id="app",
            app_secret="sec",
            open_id="ou_user",
            client_factory=_Client,
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                store,
                "mark_receipt",
                lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")),
            )
            with pytest.raises(OSError, match="disk full"):
                svc.dispatch_pending()

    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        "storage:\n  backend: feishu\nnotifications:\n  feishu:\n    enabled: true\n",
    )
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path))
    db_path = tmp_path / "effects.sqlite3"
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(db_path))

    store = CashFlowEffectStore.initialize(db_path=db_path, cutover_date="2026-10-01")
    calls: list = []
    _seed_interrupted(store, "interrupted", calls)
    store.enqueue_receipt(
        receipt_key="pending_stay",
        receipt_type="runtime_error",
        payload={"scope": "synthetic"},
    )
    assert len(calls) == 2  # init + send once

    # 1. Notifications disabled: CLI reports unknown=1 + interrupted key, exits 1, converts sending -> unknown, keeps pending untouched
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "false")
    capsys.readouterr()
    exit_disabled = pm.main(["receipts", "dispatch", "--confirm", "--json"])
    assert exit_disabled == 1
    out_disabled = json.loads(capsys.readouterr().out)
    assert out_disabled["success"] is False
    eff_branch = out_disabled["branches"]["cash_flow_effects"]
    assert eff_branch["success"] is False
    assert eff_branch["status"] == "skipped"
    assert eff_branch["reason"] == "notifications_disabled"
    assert eff_branch["attempted"] == 0
    assert eff_branch["unknown"] == 1
    assert eff_branch["interrupted_receipt_keys"] == ["interrupted"]
    assert [r["receipt_key"] for r in store.list_pending_receipts()] == ["pending_stay"]
    with store._connect() as conn:
        row = conn.execute(
            "SELECT status, last_error FROM cash_flow_effect_receipts WHERE receipt_key = 'interrupted'"
        ).fetchone()
    assert row["status"] == "unknown"
    assert row["last_error"] == "send interrupted"
    assert len(calls) == 2

    # 2. Invalid switch on a second interrupted receipt: also recovers & reports interrupted key under lock
    db_path2 = tmp_path / "effects_invalid.sqlite3"
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(db_path2))
    store2 = CashFlowEffectStore.initialize(db_path=db_path2, cutover_date="2026-10-01")
    calls2: list = []
    _seed_interrupted(store2, "interrupted_invalid", calls2)
    store2.enqueue_receipt(
        receipt_key="pending_stay_2",
        receipt_type="runtime_error",
        payload={"scope": "synthetic"},
    )

    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "flase")
    capsys.readouterr()
    exit_invalid = pm.main(["receipts", "dispatch", "--confirm", "--json"])
    assert exit_invalid == 1
    out_invalid = json.loads(capsys.readouterr().out)
    eff_invalid = out_invalid["branches"]["cash_flow_effects"]
    assert eff_invalid["success"] is False
    assert eff_invalid["status"] == "failed"
    assert eff_invalid["attempted"] == 0
    assert eff_invalid["unknown"] == 1
    assert eff_invalid["interrupted_receipt_keys"] == ["interrupted_invalid"]
    assert [r["receipt_key"] for r in store2.list_pending_receipts()] == ["pending_stay_2"]
    assert len(calls2) == 2

    # 3. Re-enable notifications: interrupted receipt is NOT resent; pending receipt sends cleanly
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "true")
    re_calls: list = []

    class _ReClient:
        def __init__(self, *, app_id, app_secret):
            re_calls.append(("init", app_id))

        def send_post_message(self, *, open_id, markdown):
            re_calls.append(("send", open_id))
            return {"message_id": "om_re"}

    re_res = CashFlowEffectReceiptService(
        store=store,
        app_id="app",
        app_secret="sec",
        open_id="ou_user",
        client_factory=_ReClient,
    ).dispatch_pending()
    assert re_res["success"] is True
    assert re_res["attempted"] == 1
    assert re_res["sent"] == 1
    assert re_res["unknown"] == 0
    assert re_res["interrupted_receipt_keys"] == []
    assert [r["receipt_key"] for r in re_res["results"]] == ["pending_stay"]
    assert len(re_calls) == 2

    # 4. Mutex with an in-flight send: holding per-DB process lock prevents disabled dispatch from misclassifying in-flight sending
    db_path3 = tmp_path / "effects_mutex.sqlite3"
    store3 = CashFlowEffectStore.initialize(db_path=db_path3, cutover_date="2026-10-01")
    store3.enqueue_receipt(
        receipt_key="inflight",
        receipt_type="runtime_error",
        payload={"scope": "synthetic"},
    )
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "false")
    lock_acquired = threading.Event()
    disabled_result: dict = {}

    def _disabled_worker():
        lock_acquired.wait(timeout=5)
        disabled_result["value"] = CashFlowEffectReceiptService(
            store=store3,
            client_factory=Mock(side_effect=AssertionError("must not send")),
        ).dispatch_pending()

    worker = threading.Thread(target=_disabled_worker)
    worker.start()
    resolved_db3 = db_path3.resolve()
    with process_lock(f"cash-flow-effect-receipts:{resolved_db3}", data_dir=resolved_db3.parent):
        store3.start_receipt_send("inflight")
        lock_acquired.set()
        time.sleep(0.1)
        # While lock is held, worker must still be waiting and row must still be sending
        assert worker.is_alive()
        with store3._connect() as conn:
            assert (
                conn.execute(
                    "SELECT status FROM cash_flow_effect_receipts WHERE receipt_key = 'inflight'"
                ).fetchone()["status"]
                == "sending"
            )
        store3.mark_receipt("inflight", success=True, message_id="om_inflight")
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert disabled_result["value"]["success"] is True
    assert disabled_result["value"]["unknown"] == 0
    assert disabled_result["value"]["interrupted_receipt_keys"] == []
    with store3._connect() as conn:
        assert (
            conn.execute(
                "SELECT status FROM cash_flow_effect_receipts WHERE receipt_key = 'inflight'"
            ).fetchone()["status"]
            == "sent"
        )


def test_disabled_and_invalid_notifications_allow_expired_operation_receipt_resolution(
    tmp_path, monkeypatch, capsys
):
    """Finding 21: expired sending operation receipts can transition to unknown and be manually resolved even when disabled/invalid."""
    import json

    _clear_feishu_env(
        monkeypatch,
        tmp_path,
        "storage:\n  backend: feishu\nnotifications:\n  feishu:\n    enabled: false\n",
    )
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_DB_PATH", str(tmp_path / "missing_effects.sqlite3"))

    clock = [datetime(2026, 8, 16, 10, 0, 0)]
    db_path = tmp_path / "pm_operation_state.sqlite3"
    op_store = OperationStateStore(db_path, now_factory=lambda: clock[0])

    def _seed_sending(key: str, claim_id: str) -> None:
        op_store.enqueue_operation_receipt(
            receipt_key=key,
            receipt_type="holding_case_discovered",
            payload={"case_key": key},
        )
        claimed = op_store.claim_due_operation_receipts(limit=1, receipt_key=key, claim_id=claim_id)
        assert [row["receipt_key"] for row in claimed] == [key]
        op_store.start_operation_receipt_send(receipt_key=key, claim_id=claim_id)

    _seed_sending("op_mark_sent", "c1")
    _seed_sending("op_retry_invalid", "c2")
    _seed_sending("op_direct_resolve", "c3")
    op_store.enqueue_operation_receipt(
        receipt_key="op_pending",
        receipt_type="holding_case_discovered",
        payload={"case_key": "op_pending"},
    )

    clock[0] = datetime(2026, 8, 16, 10, 3, 0)
    _seed_sending("op_inflight", "c4")

    orig_store_cls = OperationStateStore
    monkeypatch.setattr(
        "src.app.nav_receipt_outbox_service.OperationStateStore",
        lambda *a, **kw: orig_store_cls(db_path, now_factory=lambda: clock[0]),
    )
    monkeypatch.setattr(
        "src.app.operation_receipt_outbox_service.OperationStateStore",
        lambda *a, **kw: orig_store_cls(db_path, now_factory=lambda: clock[0]),
    )
    send_mock = Mock(side_effect=AssertionError("must not send while disabled/invalid"))

    # 1. Minute 4 (lease NOT expired): disabled dispatch leaves sending untouched, resolve rejects
    clock[0] = datetime(2026, 8, 16, 10, 4, 0)
    dis_min4 = OperationReceiptOutboxService(
        store=op_store,
        renderers={"holding_case_discovered": send_mock},
    ).dispatch_pending()
    assert dis_min4["success"] is True
    assert dis_min4["status"] == "skipped"
    assert dis_min4["attempted"] == 0
    assert op_store.get_operation_receipt("op_mark_sent")["status"] == "sending"
    assert op_store.get_operation_receipt("op_pending")["status"] == "pending"
    with pytest.raises(ValueError, match="operation receipt is not unknown: op_mark_sent: sending"):
        pm.main([
            "receipts", "resolve",
            "--receipt-key", "op_mark_sent",
            "--decision", "mark-sent",
            "--confirm", "--json",
        ])

    # 2. Minute 6 (op_mark_sent / op_retry_invalid / op_direct_resolve expired; op_inflight at 10:03 NOT expired)
    clock[0] = datetime(2026, 8, 16, 10, 6, 0)

    # 2a. Direct resolve WITHOUT prior dispatch succeeds atomically for expired target, rejects non-expired inflight
    capsys.readouterr()
    assert pm.main([
        "receipts", "resolve",
        "--receipt-key", "op_direct_resolve",
        "--decision", "mark-sent",
        "--confirm", "--json",
    ]) == 0
    direct_out = json.loads(capsys.readouterr().out)
    assert direct_out["success"] is True
    assert direct_out["receipt"]["status"] == "sent"
    assert direct_out["receipt"]["claim_id"] is None
    assert "mark-sent" in (direct_out["receipt"]["last_error"] or "")
    assert op_store.get_operation_receipt("op_inflight")["status"] == "sending"
    assert op_store.get_operation_receipt("op_pending")["status"] == "pending"

    with pytest.raises(ValueError, match="operation receipt is not unknown: op_inflight: sending"):
        pm.main([
            "receipts", "resolve",
            "--receipt-key", "op_inflight",
            "--decision", "mark-sent",
            "--confirm", "--json",
        ])

    # 2b. Disabled CLI dispatch transitions expired sending -> unknown without claiming pending or sending
    capsys.readouterr()
    assert pm.main(["receipts", "dispatch", "--confirm", "--json"]) == 0
    dis_out = json.loads(capsys.readouterr().out)
    assert dis_out["branches"]["operations"]["status"] == "skipped"
    assert dis_out["branches"]["operations"]["attempted"] == 0
    assert op_store.get_operation_receipt("op_mark_sent")["status"] == "unknown"
    assert op_store.get_operation_receipt("op_retry_invalid")["status"] == "unknown"
    assert op_store.get_operation_receipt("op_inflight")["status"] == "sending"
    assert op_store.get_operation_receipt("op_pending")["status"] == "pending"

    # Resolve mark-sent while disabled
    capsys.readouterr()
    assert pm.main([
        "receipts", "resolve",
        "--receipt-key", "op_mark_sent",
        "--decision", "mark-sent",
        "--confirm", "--json",
    ]) == 0
    mark_out = json.loads(capsys.readouterr().out)
    assert mark_out["success"] is True
    assert mark_out["receipt"]["status"] == "sent"
    assert "mark-sent" in (mark_out["receipt"]["last_error"] or "")

    # 2c. Invalid switch: also expires expired sending on dispatch and allows resolve retry without sending
    _seed_sending("op_invalid_exp", "c5")
    clock[0] = datetime(2026, 8, 16, 10, 12, 0)
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "flase")

    inv_dis = OperationReceiptOutboxService(
        store=op_store,
        renderers={"holding_case_discovered": send_mock},
    ).dispatch_pending(receipt_key="op_invalid_exp")
    assert inv_dis["success"] is False
    assert inv_dis["status"] == "failed"
    assert inv_dis["attempted"] == 0
    assert op_store.get_operation_receipt("op_invalid_exp")["status"] == "unknown"
    assert op_store.get_operation_receipt("op_pending")["status"] == "pending"

    capsys.readouterr()
    assert pm.main([
        "receipts", "resolve",
        "--receipt-key", "op_retry_invalid",
        "--decision", "retry",
        "--confirm", "--json",
    ]) == 0
    retry_out = json.loads(capsys.readouterr().out)
    assert retry_out["success"] is True
    assert retry_out["receipt"]["status"] == "failed"
    assert "retry" in (retry_out["receipt"]["last_error"] or "")

    # While disabled/invalid, retried receipt is NOT sent
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "false")
    still_off = OperationReceiptOutboxService(
        store=op_store,
        renderers={"holding_case_discovered": send_mock},
    ).dispatch_pending()
    assert still_off["attempted"] == 0
    assert op_store.get_operation_receipt("op_retry_invalid")["status"] == "failed"
    assert op_store.get_operation_receipt("op_pending")["status"] == "pending"
    send_mock.assert_not_called()

    # 3. Re-enable notifications: mark-sent receipts are NOT resent; retried + pending receipts send normally
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "true")
    sent_keys: list[str] = []
    re_res = OperationReceiptOutboxService(
        store=op_store,
        renderers={
            "holding_case_discovered": lambda payload: (
                sent_keys.append(payload["case_key"])
                or {"success": True, "delivery_state": "accepted", "message_id": f"m_{payload['case_key']}"}
            )
        },
    ).dispatch_pending()
    assert re_res["success"] is True
    assert set(sent_keys) == {"op_retry_invalid", "op_pending"}
    assert op_store.get_operation_receipt("op_mark_sent")["status"] == "sent"
    assert op_store.get_operation_receipt("op_direct_resolve")["status"] == "sent"
    assert op_store.get_operation_receipt("op_retry_invalid")["status"] == "sent"
    assert op_store.get_operation_receipt("op_pending")["status"] == "sent"
