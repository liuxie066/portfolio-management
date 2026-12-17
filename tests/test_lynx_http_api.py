"""Offline FastAPI TestClient integration tests for /api/lynx/v1/* read/write routes & OM V1 parity."""
from __future__ import annotations

from datetime import date
import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src import config
from src.app.business_calendar_service import BusinessCalendarService
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.nav_finality import NavWriteContext
from src.app.operation_state_store import OperationStateStore
from src.models import NAVHistory
from src.service.application import PortfolioService
from src.service.auth import LynxAuthConfig, PM_LYNX_API_VERSION
from src.service.http import PM_API_VERSION, create_app
from src.storage.sqlite.backup import init_sqlite_storage
from src.storage.sqlite.storage import SqliteStorage


WRITE_TOKEN = "lynx-api-integration-write-token"
READ_TOKEN = "lynx-api-integration-read-token"
WRITE_HEADERS = {"Authorization": f"Bearer {WRITE_TOKEN}"}
READ_HEADERS = {"Authorization": f"Bearer {READ_TOKEN}"}


class _StaticPriceFetcher:
    """100% offline read-only price/FX stub (zero network, zero cache writes)."""

    use_cache = False
    cache_writes = False

    def __init__(self, quotes: dict[str, dict[str, Any]], fx_rates: dict[str, str]) -> None:
        self._quotes = dict(quotes)
        self._fx_rates = dict(fx_rates)
        self.fx_service = self

    def fetch_exchange_rates(self, **_kwargs):
        return dict(self._fx_rates)

    def fetch(self, code: str, asset_name: str = "", **_kwargs):
        q = self._quotes.get(code)
        if q is None:
            return None
        return dict(q)

    def get_exchange_rates(self, **_kwargs):
        return {k: float(v) for k, v in self._fx_rates.items()}


def _snapshot_three_dbs_and_jsonl(data_dir: Path) -> dict[str, Any]:
    """Capture write_seq and exact file SHA-256 across all 3 SQLite DBs + compensation_tasks.jsonl."""
    snapshot: dict[str, Any] = {}
    for name in (
        "portfolio.sqlite3",
        "cash_flow_effects.sqlite3",
        "pm_operation_state.sqlite3",
        "compensation_tasks.jsonl",
    ):
        p = data_dir / name
        if p.is_file():
            snapshot[name] = hashlib.sha256(p.read_bytes()).hexdigest()
        else:
            snapshot[name] = None
    # Also record logical SQLite write_seq and row counts across key tables
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    with storage.connection_manager.read_connection() as conn:
        seq_row = conn.execute("SELECT value FROM db_meta WHERE key = 'write_seq'").fetchone()
        snapshot["write_seq"] = int(seq_row["value"]) if seq_row else None
        snapshot["counts"] = {
            tbl: int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            for tbl in ("accounts", "account_groups", "holdings", "cash_flow", "nav_history", "holding_audit_log")
        }
    return snapshot


def _setup_lynx_env(
    tmp_path: Path,
    monkeypatch,
    *,
    quotes: dict[str, dict[str, Any]] | None = None,
    fx_rates: dict[str, str] | None = None,
):
    data_dir = tmp_path / "pm_data"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        (
            f"data:\n  dir: {data_dir}\n"
            "storage:\n  backend: sqlite\n"
            "notifications:\n  feishu:\n    enabled: false\n"
            "cash_flow:\n  effects:\n    cutover_date: '2026-01-01'\n"
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PM_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE", "2026-01-01")
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("PM_CREDENTIAL_BACKEND", raising=False)
    monkeypatch.setattr(config, "_cached_config", None)

    class _OfflineCalendar:
        def default_nav_date(self, run_date=None):
            return date(2026, 6, 10)

        def is_business_day(self, day: date) -> bool:
            return True

        def previous_business_day(self, *, before: date) -> date:
            return date(2026, 5, 31)

    monkeypatch.setattr(
        BusinessCalendarService,
        "from_config",
        classmethod(lambda cls: _OfflineCalendar()),
    )

    def _forbid_network(*_args, **_kwargs):
        raise AssertionError("offline test must never contact external Feishu or Futu OpenD")

    import src.feishu_client as feishu_client_mod

    monkeypatch.setattr(feishu_client_mod.FeishuClient, "__init__", _forbid_network)
    try:
        import futu

        monkeypatch.setattr(futu.OpenQuoteContext, "__init__", _forbid_network)
    except Exception:
        pass

    init_sqlite_storage(
        data_dir=data_dir,
        cutover_date="2026-01-01",
        confirm=True,
    )
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    op_store = OperationStateStore(db_path=data_dir / "pm_operation_state.sqlite3")
    fetcher = _StaticPriceFetcher(
        quotes=quotes
        or {
            "600519": {"price": "1500.00", "cny_price": "1500.00"},
            "AAPL": {"price": "200.00", "cny_price": "1440.00"},
        },
        fx_rates=fx_rates or {"USDCNY": "7.20", "HKDCNY": "0.92"},
    )
    service = PortfolioService(
        storage=storage,
        price_fetcher=fetcher,
        operation_state_store=op_store,
    )
    auth_cfg = LynxAuthConfig(
        write_tokens=(WRITE_TOKEN,),
        read_tokens=(READ_TOKEN,),
        allowed_cidrs=("127.0.0.1/32", "::1/128", "100.64.0.0/10"),
    )
    app = create_app(service=service, lynx_auth_config=auth_cfg)
    client = TestClient(app, client=("100.64.0.10", 50000))
    loopback_client = TestClient(app, client=("127.0.0.1", 50000))
    return data_dir, storage, service, client, loopback_client


def test_accounts_groups_and_lossless_80digit_aggregation_e2e(tmp_path, monkeypatch):
    data_dir, storage, _, client, _ = _setup_lynx_env(
        tmp_path,
        monkeypatch,
        quotes={
            "600519": {"price": "1500.00", "cny_price": "1500.00"},
            # Deliberately omit UNPRICED_X to verify honest null handling!
        },
    )

    # Create two accounts
    r1 = client.post(
        "/api/lynx/v1/accounts",
        json={"account_id": "lx", "display_name": "LX Account", "start_year": 2026},
        headers=WRITE_HEADERS,
    )
    assert r1.status_code == 201
    assert r1.headers["x-pm-lynx-api-version"] == PM_LYNX_API_VERSION
    assert r1.json()["account"]["account_id"] == "lx"

    # Duplicate account -> 409
    r_dup = client.post("/api/lynx/v1/accounts", json={"account_id": "lx"}, headers=WRITE_HEADERS)
    assert r_dup.status_code == 409
    assert r_dup.json()["error_code"] == "ACCOUNT_ALREADY_EXISTS"

    # Invalid slug -> 422
    r_bad = client.post("/api/lynx/v1/accounts", json={"account_id": "BAD SLUG"}, headers=WRITE_HEADERS)
    assert r_bad.status_code == 422
    assert r_bad.json()["error_code"] == "INPUT_VALIDATION_ERROR"

    r2 = client.post(
        "/api/lynx/v1/accounts",
        json={"account_id": "hb", "display_name": "HB Account"},
        headers=WRITE_HEADERS,
    )
    assert r2.status_code == 201

    # Add manual holdings (preview -> confirm) with lossless Decimal strings
    create_body = {
        "broker": "平安证券",
        "asset_id": "600519",
        "asset_name": "贵州茅台",
        "asset_type": "a_stock",
        "quantity": "10.123456789012",
        "avg_cost": "1400.12345678",
        "currency": "CNY",
    }
    # Default is dry_run=True, confirm=False -> ZERO writes!
    before_dry = _snapshot_three_dbs_and_jsonl(data_dir)
    r_dry = client.post("/api/lynx/v1/accounts/lx/holdings", json=create_body, headers=WRITE_HEADERS)
    assert r_dry.status_code == 200
    assert r_dry.json()["dry_run"] is True
    assert r_dry.json()["applied"] is False
    assert r_dry.json()["holding"]["quantity"] == "10.123456789012"
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_dry

    # dry_run=True, confirm=True -> STILL ZERO writes!
    r_dry_confirm = client.post(
        "/api/lynx/v1/accounts/lx/holdings",
        json={**create_body, "dry_run": True, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_dry_confirm.status_code == 200
    assert r_dry_confirm.json()["applied"] is False
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_dry

    # dry_run=False, confirm=False -> 400 CONFIRMATION_REQUIRED, ZERO writes!
    r_no_confirm = client.post(
        "/api/lynx/v1/accounts/lx/holdings",
        json={**create_body, "dry_run": False, "confirm": False},
        headers=WRITE_HEADERS,
    )
    assert r_no_confirm.status_code == 400
    assert r_no_confirm.json()["error_code"] == "CONFIRMATION_REQUIRED"
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_dry

    # JSON float rejected -> 422!
    r_float = client.post(
        "/api/lynx/v1/accounts/lx/holdings",
        json={**create_body, "quantity": 10.125},
        headers=WRITE_HEADERS,
    )
    assert r_float.status_code == 422
    assert r_float.json()["error_code"] == "INPUT_VALIDATION_ERROR"

    # Real create with dry_run=False, confirm=True -> 201
    r_create = client.post(
        "/api/lynx/v1/accounts/lx/holdings",
        json={**create_body, "dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_create.status_code == 201
    created = r_create.json()["holding"]
    assert created["quantity"] == "10.123456789012"
    assert created["avg_cost"] == "1400.12345678"
    assert created["row_version"] == 1

    # Add an unpriced holding in hb so group overview tests honest null + valuation_completeness
    r_unpriced = client.post(
        "/api/lynx/v1/accounts/hb/holdings",
        json={
            "broker": "招商证券",
            "asset_id": "UNPRICED_X",
            "asset_name": "Unpriced Asset",
            "asset_type": "a_stock",
            "quantity": "5",
            "currency": "CNY",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_unpriced.status_code == 201

    # Create a group with deduplicated ordered members
    rg = client.post(
        "/api/lynx/v1/groups",
        json={"name": "Family Core", "account_ids": ["lx", "hb", "lx"]},
        headers=WRITE_HEADERS,
    )
    assert rg.status_code == 201
    group_id = rg.json()["group"]["group_id"]
    assert rg.json()["group"]["account_ids"] == ["lx", "hb"]
    assert rg.json()["composite_nav_supported"] is False

    # Group overview: 80-digit Decimal strings, honest null for unpriced total & weights, NO composite NAV!
    before_reads = _snapshot_three_dbs_and_jsonl(data_dir)
    rov = client.get(f"/api/lynx/v1/groups/{group_id}/overview", headers=READ_HEADERS)
    assert rov.status_code == 200
    ov = rov.json()
    assert ov["composite_nav_supported"] is False
    for forbidden in ("nav", "shares", "return_pct", "mtd_return_pct", "ytd_return_pct"):
        assert forbidden not in ov
    assert isinstance(ov["priced_total_value_cny"], str)
    assert ov["priced_total_value_cny"] == "15185.19"
    assert ov["total_value_cny"] is None
    assert ov["valuation_completeness"]["unpriced_holding_count"] == 1
    assert "UNPRICED_X" in ov["valuation_completeness"]["missing_price_codes"]

    # Ad-hoc overview with single priced account returns exact total and weights as strings
    r_adhoc = client.post(
        "/api/lynx/v1/groups/adhoc/overview",
        json={"account_ids": ["lx"]},
        headers=READ_HEADERS,
    )
    assert r_adhoc.status_code == 200
    adhoc = r_adhoc.json()
    assert adhoc["composite_nav_supported"] is False
    assert adhoc["total_value_cny"] == "15185.19"
    assert adhoc["holdings"][0]["weight"] == "1.000000"

    # Single-account distribution, holdings, overview, nav, sync-and-gaps: ALL ZERO WRITES!
    assert client.get("/api/lynx/v1/accounts/lx/distribution", headers=READ_HEADERS).status_code == 200
    h_resp = client.get("/api/lynx/v1/accounts/lx/holdings", headers=READ_HEADERS)
    assert h_resp.status_code == 200
    assert h_resp.json()["holdings"][0]["quantity"] == "10.123456789012"
    assert h_resp.json()["holdings"][0]["editable_by_manual"] is True

    acc_ov = client.get("/api/lynx/v1/accounts/lx/overview", headers=READ_HEADERS)
    assert acc_ov.status_code == 200
    assert acc_ov.json()["returns"]["mtd"]["status"] == "unavailable"
    assert acc_ov.json()["returns"]["ytd"]["status"] == "unavailable"

    nav_resp = client.get("/api/lynx/v1/accounts/lx/nav", headers=READ_HEADERS)
    assert nav_resp.status_code == 200
    assert nav_resp.json()["capital_facts"]["mtd"]["status"] == "unavailable"

    sync_resp = client.get("/api/lynx/v1/status/sync-and-gaps", headers=READ_HEADERS)
    assert sync_resp.status_code == 200
    assert sync_resp.json()["storage_backend"] == "sqlite"

    # Confirm all read routes performed strictly zero writes across 3 DBs & JSONL!
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_reads

    # Archive account requires confirm=True -> 400 then 200
    assert client.patch(
        "/api/lynx/v1/accounts/hb",
        json={"status": "archived"},
        headers=WRITE_HEADERS,
    ).status_code == 400
    assert client.patch(
        "/api/lynx/v1/accounts/hb",
        json={"status": "archived", "confirm": True},
        headers=WRITE_HEADERS,
    ).status_code == 200

    # Adding archived account to a group -> 409 ARCHIVED_ACCOUNT_NOT_ALLOWED
    r_arch_grp = client.patch(
        f"/api/lynx/v1/groups/{group_id}",
        json={"account_ids": ["lx", "hb"]},
        headers=WRITE_HEADERS,
    )
    assert r_arch_grp.status_code == 409
    assert r_arch_grp.json()["error_code"] == "ARCHIVED_ACCOUNT_NOT_ALLOWED"

    # Delete group requires confirm=True and NEVER deletes underlying accounts or holdings
    assert client.delete(f"/api/lynx/v1/groups/{group_id}", headers=WRITE_HEADERS).status_code == 400
    r_del = client.delete(f"/api/lynx/v1/groups/{group_id}?confirm=true", headers=WRITE_HEADERS)
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    assert client.get("/api/lynx/v1/accounts/lx/holdings", headers=READ_HEADERS).json()["count"] == 1


def test_manual_holding_patch_version_conflict_and_batch_snapshot_preview_confirm(tmp_path, monkeypatch):
    data_dir, storage, _, client, _ = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="hybrid")
    # Seed Futu custody evidence so Futu aliases are rejected as FUTU_MANAGED_HOLDING_READONLY
    FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts").save_cash_write(
        "lx",
        {
            "account": "lx",
            "broker": "富途",
            "observed_at_utc": "2026-06-01T10:00:00Z",
        },
    )

    # Reject Futu & full-width Futu alias on manual holding create
    for futu_broker in ("富途", "Ｆｕｔｕ", "Moomoo"):
        r_futu = client.post(
            "/api/lynx/v1/accounts/lx/holdings",
            json={
                "broker": futu_broker,
                "asset_id": "AAPL",
                "asset_name": "Apple",
                "asset_type": "a_stock",
                "quantity": "10",
                "currency": "USD",
            },
            headers=WRITE_HEADERS,
        )
        assert r_futu.status_code == 409
        assert r_futu.json()["error_code"] == "FUTU_MANAGED_HOLDING_READONLY"

    # Create non-Futu holding
    r_create = client.post(
        "/api/lynx/v1/accounts/lx/holdings",
        json={
            "broker": "平安证券",
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "quantity": "100",
            "avg_cost": "1500.50",
            "currency": "CNY",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_create.status_code == 201
    record_id = r_create.json()["holding"]["record_id"]

    # Patch preview (dry_run=True default) -> zero writes
    before_patch = _snapshot_three_dbs_and_jsonl(data_dir)
    r_pp = client.patch(
        f"/api/lynx/v1/holdings/{record_id}",
        json={"expected_row_version": 1, "quantity": "120.5"},
        headers=WRITE_HEADERS,
    )
    assert r_pp.status_code == 200
    assert r_pp.json()["dry_run"] is True
    assert r_pp.json()["after"]["quantity"] == "120.5"
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_patch

    # Patch confirm -> bumps row_version to 2
    r_pc = client.patch(
        f"/api/lynx/v1/holdings/{record_id}",
        json={"expected_row_version": 1, "quantity": "120.5", "dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_pc.status_code == 200
    assert r_pc.json()["after"]["row_version"] == 2

    # Stale expected_row_version -> 409 HOLDING_VERSION_CONFLICT
    r_stale = client.patch(
        f"/api/lynx/v1/holdings/{record_id}",
        json={"expected_row_version": 1, "quantity": "130", "dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_stale.status_code == 409
    assert r_stale.json()["error_code"] == "HOLDING_VERSION_CONFLICT"

    # Batch snapshot preview -> confirm
    batch_items = [
        {
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "quantity": "150",
            "avg_cost": "1480.00",
            "currency": "CNY",
        },
        {
            "asset_id": "CNY-CASH",
            "asset_name": "人民币现金",
            "asset_type": "cash",
            "quantity": "50000.25",
            "currency": "CNY",
        },
    ]
    before_batch = _snapshot_three_dbs_and_jsonl(data_dir)
    r_bp = client.post(
        "/api/lynx/v1/accounts/lx/holdings/batch-snapshot",
        json={
            "broker": "平安证券",
            "items": batch_items,
            "snapshot_as_of": "2026-06-01",
            "zero_missing_in_broker": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_bp.status_code == 200
    preview_hash = r_bp.json()["preview_hash"]
    assert r_bp.json()["dry_run"] is True
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_batch

    # Confirm without preview_hash -> 400
    r_no_hash = client.post(
        "/api/lynx/v1/accounts/lx/holdings/batch-snapshot",
        json={
            "broker": "平安证券",
            "items": batch_items,
            "snapshot_as_of": "2026-06-01",
            "zero_missing_in_broker": True,
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_no_hash.status_code == 400
    assert r_no_hash.json()["error_code"] == "CONFIRMATION_REQUIRED"

    # Mutate holding concurrently -> stale preview_hash rejected with 409 SNAPSHOT_PREVIEW_STALE
    assert client.patch(
        f"/api/lynx/v1/holdings/{record_id}",
        json={"expected_row_version": 2, "quantity": "125", "dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    ).status_code == 200
    r_b_stale = client.post(
        "/api/lynx/v1/accounts/lx/holdings/batch-snapshot",
        json={
            "broker": "平安证券",
            "items": batch_items,
            "snapshot_as_of": "2026-06-01",
            "zero_missing_in_broker": True,
            "dry_run": False,
            "confirm": True,
            "preview_hash": preview_hash,
        },
        headers=WRITE_HEADERS,
    )
    assert r_b_stale.status_code == 409
    assert r_b_stale.json()["error_code"] == "SNAPSHOT_PREVIEW_STALE"

    # Re-preview & confirm succeeds atomically
    fresh_hash = client.post(
        "/api/lynx/v1/accounts/lx/holdings/batch-snapshot",
        json={
            "broker": "平安证券",
            "items": batch_items,
            "snapshot_as_of": "2026-06-01",
            "zero_missing_in_broker": True,
        },
        headers=WRITE_HEADERS,
    ).json()["preview_hash"]
    r_bc = client.post(
        "/api/lynx/v1/accounts/lx/holdings/batch-snapshot",
        json={
            "broker": "平安证券",
            "items": batch_items,
            "snapshot_as_of": "2026-06-01",
            "zero_missing_in_broker": True,
            "dry_run": False,
            "confirm": True,
            "preview_hash": fresh_hash,
        },
        headers=WRITE_HEADERS,
    )
    assert r_bc.status_code == 200
    assert r_bc.json()["applied"] is True
    assert r_bc.json()["created_count"] == 1
    assert r_bc.json()["updated_count"] == 1


def test_cash_flow_lifecycle_idempotency_fx_confirm_discover_preview_confirm_recover(tmp_path, monkeypatch):
    data_dir, storage, _, client, _ = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="hybrid")
    # Seed a preceding final NAV on 2026-05-31 so cash-flow effects can be applied cleanly
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 5, 31),
            account="lx",
            total_value=100000.0,
            shares=100000.0,
            nav=1.0,
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="canonical_daily_nav_job",
                    nav_date=date(2026, 5, 31),
                    valuation_as_of="2026-05-31T16:00:00+08:00",
                    run_id="run-lx-20260531",
                ).to_details()
            },
        ),
        dry_run=False,
        overwrite_existing=True,
    )
    # Seed Futu custody evidence for canonical "富途" vs non-canonical alias test
    FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts").save_cash_write(
        "lx",
        {
            "account": "lx",
            "broker": "富途",
            "observed_at_utc": "2026-06-02T10:00:00Z",
        },
    )

    # 1. Non-canonical Futu alias rejected with 422 NON_CANONICAL_FUTU_BROKER
    r_alias = client.post(
        "/api/lynx/v1/cash-flows",
        json={
            "account": "lx",
            "broker": "Ｆｕｔｕ",
            "flow_date": "2026-06-01",
            "amount": "5000.00",
            "currency": "CNY",
        },
        headers=WRITE_HEADERS,
    )
    assert r_alias.status_code == 422
    assert r_alias.json()["error_code"] == "NON_CANONICAL_FUTU_BROKER"

    # 2. Canonical "富途" on managed account preview succeeds (zero writes)
    before_cf = _snapshot_three_dbs_and_jsonl(data_dir)
    r_futu_dry = client.post(
        "/api/lynx/v1/cash-flows",
        json={
            "account": "lx",
            "broker": "富途",
            "flow_date": "2026-06-01",
            "amount": "5000.00",
            "currency": "CNY",
        },
        headers=WRITE_HEADERS,
    )
    assert r_futu_dry.status_code == 200
    assert r_futu_dry.json()["managed_futu"] is True
    assert r_futu_dry.json()["dry_run"] is True
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_cf

    # 3. Non-Futu USD cash flow: dry_run -> confirm (requires client_request_id + FX evidence)
    usd_payload = {
        "account": "lx",
        "broker": "平安证券",
        "flow_date": "2026-06-01",
        "amount": "1000.00",
        "currency": "USD",
        "exchange_rate": "7.2345",
        "rate_date": "2026-06-01",
        "rate_source": "BOC_MID",
        "exchange_rate_evidence_type": "manual_supplement",
        "client_request_id": "req-usd-001",
    }
    # Missing client_request_id on real write -> 422
    r_no_reqid = client.post(
        "/api/lynx/v1/cash-flows",
        json={**usd_payload, "client_request_id": None, "dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_no_reqid.status_code == 422
    assert r_no_reqid.json()["error_code"] == "CLIENT_REQUEST_ID_REQUIRED"

    # Real create -> 201 + discovered effect
    r_cf = client.post(
        "/api/lynx/v1/cash-flows",
        json={**usd_payload, "dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_cf.status_code == 201
    cf_body = r_cf.json()
    record_id = cf_body["record_id"]
    effect_id = cf_body["effect"]["effect_id"]
    assert cf_body["replayed"] is False
    assert cf_body["discovery_status"] == "discovered"

    # Idempotent replay with same client_request_id + same payload -> 200 replayed=True
    r_replay = client.post(
        "/api/lynx/v1/cash-flows",
        json={**usd_payload, "dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["replayed"] is True
    assert r_replay.json()["record_id"] == record_id

    # Same client_request_id with different amount -> 409 CASH_FLOW_REQUEST_ID_CONFLICT
    r_req_conflict = client.post(
        "/api/lynx/v1/cash-flows",
        json={**usd_payload, "amount": "2000.00", "dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_req_conflict.status_code == 409
    assert r_req_conflict.json()["error_code"] == "CASH_FLOW_REQUEST_ID_CONFLICT"

    # Different client_request_id with same business key -> 409 CASH_FLOW_DEDUP_CONFLICT
    r_dedup = client.post(
        "/api/lynx/v1/cash-flows",
        json={**usd_payload, "client_request_id": "req-usd-002", "dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_dedup.status_code == 409
    assert r_dedup.json()["error_code"] == "CASH_FLOW_DEDUP_CONFLICT"

    # Read cash-flows and effects -> lossless strings, zero writes!
    before_list = _snapshot_three_dbs_and_jsonl(data_dir)
    r_list = client.get("/api/lynx/v1/cash-flows?account=lx", headers=READ_HEADERS)
    assert r_list.status_code == 200
    cf_row = r_list.json()["cash_flows"][0]
    assert cf_row["amount"] == "1000"
    assert cf_row["exchange_rate"] == "7.2345"
    assert cf_row["cny_amount"] == "7234.5"
    assert cf_row["latest_effect"]["effect_id"] == effect_id

    r_effs = client.get("/api/lynx/v1/cash-flows/effects?account=lx", headers=READ_HEADERS)
    assert r_effs.status_code == 200
    assert r_effs.json()["count"] == 1
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_list

    # Technical write: discover -> zero writes to portfolio.sqlite3!
    main_sha_before_discover = _snapshot_three_dbs_and_jsonl(data_dir)["portfolio.sqlite3"]
    r_disc = client.post(f"/api/lynx/v1/cash-flows/{record_id}/discover", headers=WRITE_HEADERS)
    assert r_disc.status_code == 200
    assert r_disc.json()["discovery_status"] == "discovered"
    assert _snapshot_three_dbs_and_jsonl(data_dir)["portfolio.sqlite3"] == main_sha_before_discover

    # Technical write: preview -> zero writes to portfolio.sqlite3!
    r_prev = client.post(
        f"/api/lynx/v1/cash-flows/effects/{effect_id}/preview",
        json={"external_action": "apply_delta"},
        headers=WRITE_HEADERS,
    )
    assert r_prev.status_code == 200
    preview_hash = r_prev.json()["preview_hash"]
    assert len(preview_hash) == 64
    assert _snapshot_three_dbs_and_jsonl(data_dir)["portfolio.sqlite3"] == main_sha_before_discover

    # Dedicated confirm: confirm=False -> 400 CONFIRMATION_REQUIRED, zero writes to portfolio.sqlite3!
    r_bad_conf = client.post(
        f"/api/lynx/v1/cash-flows/effects/{effect_id}/confirm",
        json={"preview_hash": preview_hash, "confirm": False, "external_action": "apply_delta"},
        headers=WRITE_HEADERS,
    )
    assert r_bad_conf.status_code == 400
    assert r_bad_conf.json()["error_code"] == "CONFIRMATION_REQUIRED"
    assert _snapshot_three_dbs_and_jsonl(data_dir)["portfolio.sqlite3"] == main_sha_before_discover

    # Confirm with confirm=True -> applies USD-CASH delta atomically
    r_conf = client.post(
        f"/api/lynx/v1/cash-flows/effects/{effect_id}/confirm",
        json={"preview_hash": preview_hash, "confirm": True, "external_action": "apply_delta"},
        headers=WRITE_HEADERS,
    )
    assert r_conf.status_code == 200
    assert r_conf.json()["effect"]["state"] == "applied"

    # Terminal idempotent replay with matching preview_hash -> 200 idempotent_replay=True
    r_conf_replay = client.post(
        f"/api/lynx/v1/cash-flows/effects/{effect_id}/confirm",
        json={"preview_hash": preview_hash, "confirm": True, "external_action": "apply_delta"},
        headers=WRITE_HEADERS,
    )
    assert r_conf_replay.status_code == 200
    assert r_conf_replay.json().get("idempotent_replay") is True

    # Verify USD-CASH holding was created with exact Decimal value "1000"
    holdings = client.get("/api/lynx/v1/accounts/lx/holdings", headers=READ_HEADERS).json()["holdings"]
    usd_cash = [h for h in holdings if h["asset_id"] == "USD-CASH"]
    assert len(usd_cash) == 1
    assert usd_cash[0]["quantity"] == "1000"

    # Explicit fx-confirm preview (dry_run=True default) & matching idempotent confirm
    before_fx = _snapshot_three_dbs_and_jsonl(data_dir)
    r_fx_dry = client.post(
        f"/api/lynx/v1/cash-flows/{record_id}/fx-confirm",
        json={
            "exchange_rate": "7.2345",
            "rate_date": "2026-06-01",
            "rate_source": "BOC_MID",
            "exchange_rate_evidence_type": "manual_supplement",
        },
        headers=WRITE_HEADERS,
    )
    assert r_fx_dry.status_code == 200
    assert r_fx_dry.json()["dry_run"] is True
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_fx

    r_fx_ok = client.post(
        f"/api/lynx/v1/cash-flows/{record_id}/fx-confirm",
        json={
            "exchange_rate": "7.2345",
            "rate_date": "2026-06-01",
            "rate_source": "BOC_MID",
            "exchange_rate_evidence_type": "manual_supplement",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_fx_ok.status_code == 200
    assert r_fx_ok.json()["applied"] is True

    # Recover route: dry_run=True (including confirm=True) on an applying effect -> zero writes;
    # dry_run=False, confirm=True -> resets stale cleanly!
    eff_store = CashFlowEffectStore()
    r_cf2 = client.post(
        "/api/lynx/v1/cash-flows",
        json={
            "account": "lx",
            "broker": "平安证券",
            "flow_date": "2026-06-02",
            "amount": "500.00",
            "currency": "CNY",
            "client_request_id": "req-cny-recover",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_cf2.status_code == 201
    eff2_id = r_cf2.json()["effect"]["effect_id"]
    p2 = client.post(
        f"/api/lynx/v1/cash-flows/effects/{eff2_id}/preview",
        json={"external_action": "apply_delta"},
        headers=WRITE_HEADERS,
    ).json()
    # Simulate an interrupted SQLite apply (no receipt in portfolio.sqlite3, preserving preview's sqlite_preconditions)
    live_eff2 = eff_store.get_effect(eff2_id)
    assert live_eff2 is not None
    conf2 = dict(live_eff2.get("confirmation") or {})
    conf2.setdefault("storage_backend", "sqlite")
    conf2.setdefault(
        "sqlite_preconditions",
        [
            {
                "exists": False,
                "record_id": None,
                "row_version": None,
            }
        ],
    )
    eff_store.update_effect(
        eff2_id,
        state="applying",
        fields={
            "confirmation_json": conf2,
            "preview_hash": p2["preview_hash"],
        },
        event_type="apply_started",
    )

    before_rec = _snapshot_three_dbs_and_jsonl(data_dir)
    r_rec_dry = client.post(
        f"/api/lynx/v1/cash-flows/effects/{eff2_id}/recover",
        json={"dry_run": True, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_rec_dry.status_code == 200
    assert r_rec_dry.json()["resolution"] == "reset_stale_repreview"
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_rec

    r_rec_apply = client.post(
        f"/api/lynx/v1/cash-flows/effects/{eff2_id}/recover",
        json={"dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_rec_apply.status_code == 200
    assert r_rec_apply.json()["resolution"] == "reset_stale_repreview"
    assert r_rec_apply.json()["effect"]["state"] == "stale"


def test_account_nav_returns_futu_sync_and_om_v1_zero_regression(tmp_path, monkeypatch):
    data_dir, storage, service, client, loopback_client = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="lx", display_name="LX", start_year=2026)

    # Seed 3 NAV records spanning prior year anchor, prior month anchor, and current month
    for nav_date_val, total_val, nav_val in (
        (date(2025, 12, 31), 100000.0, 1.0),
        (date(2026, 5, 31), 110000.0, 1.1),
        (date(2026, 6, 10), 121000.0, 1.21),
    ):
        nav_row = NAVHistory(
            date=nav_date_val,
            account="lx",
            total_value=total_val,
            shares=100000.0,
            nav=nav_val,
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="canonical_daily_nav_job",
                    nav_date=nav_date_val,
                    valuation_as_of=f"{nav_date_val.isoformat()}T16:00:00+08:00",
                    run_id=f"run-lx-{nav_date_val.isoformat()}",
                ).to_details()
            },
        )
        storage.write_nav_record(nav_row, dry_run=False, overwrite_existing=True)

    # Lynx single-account overview & nav compute lossless Decimal returns & capital_facts
    ov = client.get("/api/lynx/v1/accounts/lx/overview", headers=READ_HEADERS).json()
    assert ov["returns"]["mtd"]["status"] == "ok"
    assert ov["returns"]["mtd"]["return_pct"] == "10"
    assert ov["returns"]["ytd"]["status"] == "ok"
    assert ov["returns"]["ytd"]["return_pct"] == "21"
    assert ov["returns"]["since_inception"]["status"] == "ok"
    assert ov["returns"]["since_inception"]["return_pct"] == "21"

    nav_doc = client.get(
        "/api/lynx/v1/accounts/lx/nav?days=400&as_of_month=2026-06",
        headers=READ_HEADERS,
    ).json()
    assert nav_doc["latest"]["nav"] == "1.21"
    assert nav_doc["latest"]["finality"]["status"] == "final"
    assert nav_doc["capital_facts"]["mtd"]["status"] == "ok"
    assert nav_doc["capital_facts"]["mtd"]["amounts"]["opening_assets"] == "110000"
    assert nav_doc["capital_facts"]["mtd"]["amounts"]["ending_assets"] == "121000"
    assert nav_doc["capital_facts"]["mtd"]["amounts"]["period_pnl"] == "11000"

    # Controlled futu-sync route delegates with dry_run=True default and enforces confirm=True
    sync_calls: list[dict[str, Any]] = []

    def _fake_sync(**kwargs):
        sync_calls.append(kwargs)
        return {
            "success": True,
            "account": kwargs["account"],
            "broker": "富途",
            "dry_run": kwargs["dry_run"],
            "source": "futu_opend",
            "source_snapshot_id": "snap-1",
            "sync_run_id": "run-1",
            "stages": {},
            "positions": [],
        }

    monkeypatch.setattr(service, "sync_futu_holdings", _fake_sync)
    assert client.post("/api/lynx/v1/accounts/lx/futu-sync", headers=WRITE_HEADERS).status_code == 200
    assert sync_calls[-1]["dry_run"] is True
    assert client.post(
        "/api/lynx/v1/accounts/lx/futu-sync",
        json={"dry_run": False, "confirm": False},
        headers=WRITE_HEADERS,
    ).status_code == 400
    assert client.post(
        "/api/lynx/v1/accounts/lx/futu-sync",
        json={"dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    ).status_code == 200
    assert sync_calls[-1]["dry_run"] is False
    assert sync_calls[-1]["confirm"] is True

    # OM /api/v1/* over loopback remains 100% compatible with zero Lynx pollution
    om_accounts = loopback_client.get("/api/v1/accounts")
    assert om_accounts.status_code == 200
    assert om_accounts.headers["x-pm-api-version"] == PM_API_VERSION
    assert "x-pm-lynx-api-version" not in om_accounts.headers
    assert "storage_backend" not in om_accounts.json()

    om_nav = loopback_client.get("/api/v1/nav?account=lx&days=400")
    assert om_nav.status_code == 200
    assert om_nav.headers["x-pm-api-version"] == PM_API_VERSION
    assert "storage_backend" not in om_nav.json()
    assert om_nav.json()["latest"]["details"]["finality"]["status"] == "final"

    om_cf = loopback_client.get("/api/v1/cash-flows?account=lx")
    assert om_cf.status_code == 200
    assert om_cf.json()["schema_version"] == "portfolio.cash_flows.v1"
    assert om_cf.json()["complete"] is True


def test_lynx_404_mapping_and_managed_futu_cash_flow_record_only_e2e(tmp_path, monkeypatch):
    data_dir, storage, _, client, _ = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="futu_opend")
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 5, 31),
            account="lx",
            total_value=100000.0,
            shares=100000.0,
            nav=1.0,
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="canonical_daily_nav_job",
                    nav_date=date(2026, 5, 31),
                    valuation_as_of="2026-05-31T16:00:00+08:00",
                    run_id="run-lx-futu",
                ).to_details()
            },
        ),
        dry_run=False,
        overwrite_existing=True,
    )
    evidence_store = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    evidence_store.save_cash_write(
        "lx",
        {
            "status": "verified",
            "snapshot_id": "sync-futu-01",
            "cash_read_started_at": "2026-06-02T12:00:00+08:00",
            "observed_at_utc": "2026-06-02T04:00:05Z",
        },
    )

    # 404 checks across accounts, groups, holdings, and effects
    assert client.get("/api/lynx/v1/accounts/missing/overview", headers=READ_HEADERS).status_code == 404
    assert client.get("/api/lynx/v1/groups/missing_grp/overview", headers=READ_HEADERS).status_code == 404
    assert client.patch(
        "/api/lynx/v1/holdings/hld_missing",
        json={"expected_row_version": 1, "quantity": "10"},
        headers=WRITE_HEADERS,
    ).status_code == 404
    assert client.post(
        "/api/lynx/v1/cash-flows/effects/cfe_missing/preview",
        json={"external_action": "apply_delta"},
        headers=WRITE_HEADERS,
    ).status_code == 404

    # Managed Futu canonical "富途" cash flow: create -> preview (with futu_posting) -> confirm (record_only, 0 holdings write)
    r_cf = client.post(
        "/api/lynx/v1/cash-flows",
        json={
            "account": "lx",
            "broker": "富途",
            "flow_date": "2026-06-01",
            "amount": "20000.00",
            "currency": "CNY",
            "client_request_id": "req-futu-cny-1",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_cf.status_code == 201
    eff_id = r_cf.json()["effect"]["effect_id"]

    # Missing futu_posting on managed Futu preview -> rejected
    r_no_proof = client.post(
        f"/api/lynx/v1/cash-flows/effects/{eff_id}/preview",
        json={},
        headers=WRITE_HEADERS,
    )
    assert r_no_proof.status_code == 422

    # Valid futu_posting -> record_only preview -> confirm with ZERO writes to portfolio.sqlite3!
    posting = {"reference": "FUTU-DEP-20260601-01", "posted_at": "2026-06-01T10:00:00+08:00"}
    r_prev = client.post(
        f"/api/lynx/v1/cash-flows/effects/{eff_id}/preview",
        json={"futu_posting": posting},
        headers=WRITE_HEADERS,
    )
    assert r_prev.status_code == 200
    assert r_prev.json()["success"] is True
    assert r_prev.json()["mode"] == "record_only"
    p_hash = r_prev.json()["preview_hash"]

    main_sha_before = _snapshot_three_dbs_and_jsonl(data_dir)["portfolio.sqlite3"]
    r_conf = client.post(
        f"/api/lynx/v1/cash-flows/effects/{eff_id}/confirm",
        json={"preview_hash": p_hash, "confirm": True, "futu_posting": posting},
        headers=WRITE_HEADERS,
    )
    assert r_conf.status_code == 200
    assert r_conf.json()["success"] is True
    assert r_conf.json()["effect"]["state"] == "record_only"
    assert _snapshot_three_dbs_and_jsonl(data_dir)["portfolio.sqlite3"] == main_sha_before


def _seed_final_nav(storage: SqliteStorage, account_id: str, nav_date_val: date, total_val: float, nav_val: float) -> None:
    storage.write_nav_record(
        NAVHistory(
            date=nav_date_val,
            account=account_id,
            total_value=total_val,
            shares=total_val / nav_val if nav_val else 0.0,
            nav=nav_val,
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="canonical_daily_nav_job",
                    nav_date=nav_date_val,
                    valuation_as_of=f"{nav_date_val.isoformat()}T16:00:00+08:00",
                    run_id=f"run-{account_id}-{nav_date_val.isoformat()}",
                ).to_details()
            },
        ),
        dry_run=False,
        overwrite_existing=True,
    )


def test_capital_facts_blocks_incomplete_foreign_cash_flow_and_recalculates_after_fx_confirm(
    tmp_path,
    monkeypatch,
):
    """Finding 01: pending/unconfirmed USD cash flows must never be ignored as profit."""
    from src.domain.cash_flow_contracts import RawCashFlowRecord
    from src.service.lynx_http import _compute_lossless_capital_facts_period

    data_dir, storage, _, client, _ = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="lx", display_name="LX", start_year=2026)
    _seed_final_nav(storage, "lx", date(2025, 12, 31), 1000.0, 1.0)
    _seed_final_nav(storage, "lx", date(2026, 5, 31), 1000.0, 1.0)
    _seed_final_nav(storage, "lx", date(2026, 6, 10), 1700.0, 1.0)

    # 1. Insert a pending 100 USD deposit on ISO date 2026-06-01 (missing exchange_rate & cny_amount)
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow(
                record_id, flow_date, account, broker, amount, currency,
                flow_type, exchange_rate, cny_amount, dedup_key, source,
                remark, created_at_utc, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 'manual', ?, ?, ?)
            """,
            (
                "cf_pending_usd_01",
                "2026-06-01",
                "lx",
                "平安证券",
                "100",
                "USD",
                "pending fx",
                "2026-06-01T00:00:00Z",
                "2026-06-01T00:00:00Z",
            ),
        )

    before_read = _snapshot_three_dbs_and_jsonl(data_dir)
    nav_resp = client.get(
        "/api/lynx/v1/accounts/lx/nav?days=400&as_of_month=2026-06",
        headers=READ_HEADERS,
    )
    assert nav_resp.status_code == 200
    cf_doc = nav_resp.json()["capital_facts"]
    assert cf_doc["mtd"]["status"] == "unavailable"
    assert cf_doc["mtd"]["reason"] == "incomplete_cash_flows_in_period"
    assert cf_doc["mtd"]["amounts"] is None
    assert cf_doc["mtd"]["incomplete_record_ids"] == ["cf_pending_usd_01"]
    assert cf_doc["ytd"]["status"] == "unavailable"
    assert cf_doc["ytd"]["amounts"] is None
    assert cf_doc["ytd"]["incomplete_record_ids"] == ["cf_pending_usd_01"]
    # Strictly zero writes on GET
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_read

    # 2. Confirm FX via Lynx fx-confirm -> reconciles cash_flow & persists FX evidence -> recalculates!
    fx_resp = client.post(
        "/api/lynx/v1/cash-flows/cf_pending_usd_01/fx-confirm",
        json={
            "exchange_rate": "7.2",
            "rate_date": "2026-06-01",
            "rate_source": "BOC_MID",
            "exchange_rate_evidence_type": "manual_supplement",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert fx_resp.status_code == 200
    assert fx_resp.json()["applied"] is True

    nav_after = client.get(
        "/api/lynx/v1/accounts/lx/nav?days=400&as_of_month=2026-06",
        headers=READ_HEADERS,
    ).json()["capital_facts"]
    assert nav_after["mtd"]["status"] == "ok"
    assert nav_after["mtd"]["amounts"]["opening_assets"] == "1000"
    assert nav_after["mtd"]["amounts"]["external_cash_flow"] == "720"
    assert nav_after["mtd"]["amounts"]["period_pnl"] == "-20"
    assert nav_after["mtd"]["amounts"]["ending_assets"] == "1700"
    assert nav_after["ytd"]["status"] == "ok"
    assert nav_after["ytd"]["amounts"]["external_cash_flow"] == "720"
    assert nav_after["ytd"]["amounts"]["period_pnl"] == "-20"

    # 3. Completed USD row in DB WITHOUT FX confirmation in OperationStateStore -> blocked!
    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow(
                record_id, flow_date, account, broker, amount, currency,
                flow_type, exchange_rate, cny_amount, dedup_key, source,
                remark, created_at_utc, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, 'DEPOSIT', '7.1', '71', ?, 'manual', ?, ?, ?)
            """,
            (
                "cf_unconfirmed_fx_02",
                "2026-06-02",
                "lx",
                "平安证券",
                "10",
                "USD",
                "deadbeef12345678",
                "missing fx confirmation",
                "2026-06-02T00:00:00Z",
                "2026-06-02T00:00:00Z",
            ),
        )
    nav_unconfirmed = client.get(
        "/api/lynx/v1/accounts/lx/nav?days=400&as_of_month=2026-06",
        headers=READ_HEADERS,
    ).json()["capital_facts"]
    assert nav_unconfirmed["mtd"]["status"] == "unavailable"
    assert nav_unconfirmed["mtd"]["amounts"] is None
    assert "cf_unconfirmed_fx_02" in nav_unconfirmed["mtd"]["incomplete_record_ids"]

    # 4. Direct unit coverage for epoch-ms timestamp, ISO datetime, out-of-period, and unparseable dates
    nav_rows = [
        {"date": "2025-12-31", "total_value": "1000"},
        {"date": "2026-05-31", "total_value": "1000"},
        {"date": "2026-06-10", "total_value": "1700"},
    ]

    class _FakeRawStorage:
        def __init__(self, rows):
            self._rows = rows

        def get_raw_cash_flows(self, account: str):
            return list(self._rows)

    # Epoch-ms timestamp for 2026-06-01 08:00:00+08:00 (2026-06-01T00:00:00Z = 1780272000000)
    ts_row = RawCashFlowRecord(
        record_id="cf_ts_in_period",
        raw_fields={"flow_date": 1780272000000, "account": "lx", "broker": "平安证券", "amount": "100", "currency": "USD"},
    )
    res_ts = _compute_lossless_capital_facts_period(
        storage=_FakeRawStorage([ts_row]),
        account_id="lx",
        nav_rows=nav_rows,
        period="mtd",
        as_of_month="2026-06",
        today=date(2026, 6, 15),
    )
    assert res_ts["status"] == "unavailable"
    assert res_ts["incomplete_record_ids"] == ["cf_ts_in_period"]

    # Out-of-period incomplete row on 2026-05-15: must NOT block MTD 2026-06, MUST block YTD 2026
    may_row = RawCashFlowRecord(
        record_id="cf_may_pending",
        raw_fields={"flow_date": "2026-05-15T12:00:00Z", "account": "lx", "broker": "平安证券", "amount": "50", "currency": "USD"},
    )
    res_mtd_out = _compute_lossless_capital_facts_period(
        storage=_FakeRawStorage([may_row]),
        account_id="lx",
        nav_rows=nav_rows,
        period="mtd",
        as_of_month="2026-06",
        today=date(2026, 6, 15),
    )
    assert res_mtd_out["status"] == "ok"
    assert res_mtd_out["amounts"]["period_pnl"] == "700"

    res_ytd_in = _compute_lossless_capital_facts_period(
        storage=_FakeRawStorage([may_row]),
        account_id="lx",
        nav_rows=nav_rows,
        period="ytd",
        as_of_month="2026-06",
        today=date(2026, 6, 15),
    )
    assert res_ytd_in["status"] == "unavailable"
    assert res_ytd_in["incomplete_record_ids"] == ["cf_may_pending"]

    # Unparseable/missing date fails closed
    bad_date_row = RawCashFlowRecord(
        record_id="cf_bad_date",
        raw_fields={"flow_date": "not-a-date", "account": "lx", "broker": "平安证券", "amount": "50", "currency": "USD"},
    )
    res_bad = _compute_lossless_capital_facts_period(
        storage=_FakeRawStorage([bad_date_row]),
        account_id="lx",
        nav_rows=nav_rows,
        period="mtd",
        as_of_month="2026-06",
        today=date(2026, 6, 15),
    )
    assert res_bad["status"] == "unavailable"
    assert res_bad["incomplete_record_ids"] == ["cf_bad_date"]


def test_strict_bool_and_int_reject_coerced_inputs_across_lynx_routes_with_zero_writes(
    tmp_path,
    monkeypatch,
):
    """Finding 02: StrictBool / StrictInt must reject 0/1/string/float/bool coercions across all Lynx routes."""
    data_dir, storage, _, client, _ = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="lx", display_name="LX")
    storage.groups.create_group(group_id="g1", name="Core", account_ids=["lx"])

    # Seed one valid manual holding (row_version=1) for PATCH tests
    r_seed = client.post(
        "/api/lynx/v1/accounts/lx/holdings",
        json={
            "broker": "平安证券",
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "quantity": "1",
            "currency": "CNY",
            "avg_cost": "1500",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_seed.status_code == 201
    holding_rid = r_seed.json()["holding"]["record_id"]

    before_all = _snapshot_three_dbs_and_jsonl(data_dir)
    coerced_cases = [
        # Holdings create: dry_run=0, confirm=1, string bool, contract_multiplier=True/1.0/"100"
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings",
            {
                "broker": "平安证券",
                "asset_id": "000858",
                "asset_name": "五粮液",
                "asset_type": "stock",
                "quantity": "10",
                "currency": "CNY",
                "dry_run": 0,
                "confirm": 1,
            },
        ),
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings",
            {
                "broker": "平安证券",
                "asset_id": "000858",
                "asset_name": "五粮液",
                "asset_type": "stock",
                "quantity": "10",
                "currency": "CNY",
                "dry_run": "false",
                "confirm": "true",
            },
        ),
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings",
            {
                "broker": "平安证券",
                "asset_id": "US.AAPL260619C00200000",
                "asset_name": "AAPL Call",
                "asset_type": "option",
                "quantity": "1",
                "currency": "USD",
                "contract_multiplier": True,
            },
        ),
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings",
            {
                "broker": "平安证券",
                "asset_id": "US.AAPL260619C00200000",
                "asset_name": "AAPL Call",
                "asset_type": "option",
                "quantity": "1",
                "currency": "USD",
                "contract_multiplier": 1.0,
            },
        ),
        # Holdings patch: expected_row_version=True / 1.0 / "1", dry_run=0, confirm=1
        (
            "PATCH",
            f"/api/lynx/v1/holdings/{holding_rid}",
            {"expected_row_version": True, "quantity": "2", "dry_run": False, "confirm": True},
        ),
        (
            "PATCH",
            f"/api/lynx/v1/holdings/{holding_rid}",
            {"expected_row_version": 1.0, "quantity": "2"},
        ),
        (
            "PATCH",
            f"/api/lynx/v1/holdings/{holding_rid}",
            {"expected_row_version": "1", "quantity": "2"},
        ),
        (
            "PATCH",
            f"/api/lynx/v1/holdings/{holding_rid}",
            {"expected_row_version": 1, "quantity": "2", "dry_run": 0, "confirm": 1},
        ),
        # Batch snapshot: coerced flags & item contract_multiplier
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings/batch-snapshot",
            {
                "broker": "平安证券",
                "items": [],
                "snapshot_as_of": "2026-06-01",
                "zero_missing_in_broker": 1,
                "dry_run": 0,
                "confirm": 1,
            },
        ),
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings/batch-snapshot",
            {
                "broker": "平安证券",
                "items": [
                    {
                        "asset_id": "600519",
                        "asset_name": "贵州茅台",
                        "asset_type": "stock",
                        "quantity": "1",
                        "currency": "CNY",
                        "contract_multiplier": True,
                    }
                ],
                "snapshot_as_of": "2026-06-01",
            },
        ),
        # Cash-flow create, fx-confirm, effect preview/confirm/recover, futu-sync
        (
            "POST",
            "/api/lynx/v1/cash-flows",
            {
                "account": "lx",
                "broker": "平安证券",
                "flow_date": "2026-06-01",
                "amount": "100",
                "currency": "CNY",
                "dry_run": 0,
                "confirm": 1,
            },
        ),
        (
            "POST",
            "/api/lynx/v1/cash-flows/cf_1/fx-confirm",
            {
                "exchange_rate": "7.2",
                "rate_date": "2026-06-01",
                "rate_source": "BOC",
                "dry_run": 0,
                "confirm": 1,
            },
        ),
        ("POST", "/api/lynx/v1/cash-flows/effects/eff_1/preview", {"historical_apply": 1}),
        (
            "POST",
            "/api/lynx/v1/cash-flows/effects/eff_1/confirm",
            {"preview_hash": "a" * 64, "confirm": 1, "historical_apply": "true"},
        ),
        ("POST", "/api/lynx/v1/cash-flows/effects/eff_1/recover", {"dry_run": 0, "confirm": 1}),
        (
            "POST",
            "/api/lynx/v1/accounts/lx/futu-sync",
            {"dry_run": 0, "confirm": 1, "allow_empty_stock_snapshot": 1},
        ),
        # Account/group metadata & adhoc overview
        ("POST", "/api/lynx/v1/accounts", {"account_id": "acc_bad", "nav_enabled": 1}),
        ("POST", "/api/lynx/v1/accounts", {"account_id": "acc_bad", "start_year": True}),
        ("PATCH", "/api/lynx/v1/accounts/lx", {"status": "archived", "confirm": 1}),
        ("PATCH", "/api/lynx/v1/accounts/lx", {"start_year": 2026.0}),
        ("POST", "/api/lynx/v1/groups", {"name": "Bad", "display_order": True}),
        ("PATCH", "/api/lynx/v1/groups/g1", {"archived": 1}),
        ("PATCH", "/api/lynx/v1/groups/g1", {"display_order": False}),
        ("DELETE", "/api/lynx/v1/groups/g1", {"confirm": 1}),
        ("POST", "/api/lynx/v1/groups/adhoc/overview", {"account_ids": ["lx"], "include_cash": 1}),
        ("POST", "/api/lynx/v1/groups/adhoc/overview", {"account_ids": ["lx"], "price_timeout": True}),
    ]
    for method, path, body in coerced_cases:
        resp = client.request(method, path, json=body, headers=WRITE_HEADERS)
        assert resp.status_code == 422, (method, path, body, resp.status_code, resp.text)
        assert resp.json()["error_code"] == "INPUT_VALIDATION_ERROR"

    # Zero mutations across all three SQLite databases and compensation JSONL
    assert _snapshot_three_dbs_and_jsonl(data_dir) == before_all

    # Query params still parse standard string booleans normally
    del_ok = client.delete("/api/lynx/v1/groups/g1?confirm=true", headers=WRITE_HEADERS)
    assert del_ok.status_code == 200
    assert del_ok.json()["success"] is True


def test_account_overview_blocker_count_and_dual_track_freshness_match_sync_status(
    tmp_path,
    monkeypatch,
):
    """Finding 03: single-account overview blocker_count and dual-track freshness must match sync-and-gaps."""
    data_dir, storage, _, client, _ = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="manual")
    # Insert a non-Futu holding WITHOUT manual_snapshot_at_utc -> manual_snapshot_status == "missing"
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="平安证券",
        asset_id="600519",
        asset_name="贵州茅台",
        asset_type="a_stock",
        quantity="10",
        currency="CNY",
        avg_cost="1500",
        data_source="manual",
    )
    # Insert a non-final NAV -> NAV_NOT_FINAL blocker!
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 6, 10),
            account="lx",
            total_value=15000.0,
            shares=15000.0,
            nav=1.0,
            details={"finality": {"status": "provisional"}},
        ),
        dry_run=False,
        overwrite_existing=True,
    )

    ov1 = client.get("/api/lynx/v1/accounts/lx/overview", headers=READ_HEADERS).json()
    sg1 = client.get("/api/lynx/v1/status/sync-and-gaps?accounts=lx", headers=READ_HEADERS).json()
    assert ov1["blocker_count"] == sg1["summary"]["total_blockers"] == 1
    assert sg1["accounts"][0]["blocker_count"] == 1
    assert any(g["code"] == "NAV_NOT_FINAL" and g["severity"] == "blocker" for g in ov1["gaps"])
    assert ov1["freshness"]["manual_snapshot_status"] == "missing"
    assert ov1["freshness"]["manual_snapshot_stale"] is None
    assert ov1["freshness"]["futu_sync_status"] == "not_applicable"
    assert ov1["freshness"]["online_sync_stale"] is None

    # Now make account hybrid with stale timestamps on BOTH tracks!
    old_ts = "2020-01-01T00:00:00Z"
    storage.accounts.update_account(
        "lx",
        online_sync_at_utc=old_ts,
        manual_snapshot_at_utc=old_ts,
        actor="test",
    )
    evidence_store = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    evidence_store.save_cash_write("lx", {"status": "verified", "snapshot_id": "s1"})
    ov2 = client.get("/api/lynx/v1/accounts/lx/overview", headers=READ_HEADERS).json()
    sg2 = client.get("/api/lynx/v1/status/sync-and-gaps?accounts=lx", headers=READ_HEADERS).json()
    assert ov2["freshness"]["online_sync_at_utc"] == sg2["accounts"][0]["online_sync_at_utc"] == old_ts
    assert ov2["freshness"]["manual_snapshot_at_utc"] == sg2["accounts"][0]["manual_snapshot_at_utc"] == old_ts
    assert ov2["freshness"]["futu_sync_status"] == "stale"
    assert ov2["freshness"]["online_sync_stale"] is True
    assert ov2["freshness"]["manual_snapshot_status"] == "stale"
    assert ov2["freshness"]["manual_snapshot_stale"] is True

    # Failed Futu sync receipt -> futu_sync_status == "failed", online_sync_stale is None, blocker_count increments
    evidence_store.save(
        "lx",
        "sync-fail-01",
        {
            "schema_version": "pm.futu_sync_receipt.v1",
            "sync_run_id": "sync-fail-01",
            "account": "lx",
            "success": False,
            "failure": {"reason_code": "FUTU_SOURCE_QUERY_FAILED"},
            "source_metadata": {"observed_at_utc": "2026-06-10T01:00:00Z"},
        },
    )
    ov3 = client.get("/api/lynx/v1/accounts/lx/overview", headers=READ_HEADERS).json()
    sg3 = client.get("/api/lynx/v1/status/sync-and-gaps?accounts=lx", headers=READ_HEADERS).json()
    assert ov3["freshness"]["futu_sync_status"] == "failed"
    assert ov3["freshness"]["online_sync_stale"] is None
    assert ov3["blocker_count"] == sg3["summary"]["total_blockers"] == 2


def test_account_returns_since_inception_unavailable_when_no_nav_in_start_year(
    tmp_path,
    monkeypatch,
):
    """Finding 04: start_year after latest NAV must return unavailable/null instead of 0%."""
    _, storage, _, client, _ = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="future_start", display_name="Future", start_year=2027)
    _seed_final_nav(storage, "future_start", date(2026, 6, 1), 100000.0, 1.15)

    ov = client.get("/api/lynx/v1/accounts/future_start/overview", headers=READ_HEADERS).json()
    si = ov["returns"]["since_inception"]
    assert si["status"] == "unavailable"
    assert si["reason"] == "display_period_nav_missing"
    assert si["start_year"] == 2027
    assert si["return_pct"] is None

    # No anchor before start_year -> inception_anchor_missing
    storage.accounts.create_account(account_id="no_anchor", display_name="NoAnchor", start_year=2026)
    _seed_final_nav(storage, "no_anchor", date(2026, 6, 1), 100000.0, 1.15)
    ov_no_anchor = client.get("/api/lynx/v1/accounts/no_anchor/overview", headers=READ_HEADERS).json()
    assert ov_no_anchor["returns"]["since_inception"]["status"] == "unavailable"
    assert ov_no_anchor["returns"]["since_inception"]["reason"] == "inception_anchor_missing"
    assert ov_no_anchor["returns"]["since_inception"]["return_pct"] is None

    # Cross-year valid anchor + in-period end NAV -> ok
    _seed_final_nav(storage, "no_anchor", date(2025, 12, 31), 100000.0, 1.0)
    ov_ok = client.get("/api/lynx/v1/accounts/no_anchor/overview", headers=READ_HEADERS).json()
    assert ov_ok["returns"]["since_inception"]["status"] == "ok"
    assert ov_ok["returns"]["since_inception"]["return_pct"] == "15"


def test_futu_sync_lossless_decimal_strings_and_confirmation_400_vs_503(
    tmp_path,
    monkeypatch,
):
    """Findings 05 & 06: Lynx futu-sync returns lossless Decimal strings, maps confirm error to 400, keeps OM intact."""
    from src.app.futu_balance_sync_service import (
        FutuBalanceSyncService,
        FutuPortfolioSnapshot,
        FutuPositionSnapshot,
    )

    _, storage, _, client, loopback_client = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="futu_opend")
    # Seed an existing Futu holding with high-precision Decimal quantity in SQLite
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type="us_stock",
        quantity="12.345678901234",
        currency="USD",
        avg_cost="95.125",
        data_source="futu_sync",
    )

    fetch_called: list[str] = []

    def _fake_fetch_portfolio(_self, account: str) -> FutuPortfolioSnapshot:
        fetch_called.append(account)
        return FutuPortfolioSnapshot(
            cash_by_currency={"CNY": 1000.5, "USD": 250.25, "HKD": 0.0},
            mmf=500.75,
            positions=(
                FutuPositionSnapshot(
                    asset_id="AAPL",
                    asset_name="Apple",
                    security_type="STOCK",
                    quantity=10.0,
                    average_cost=100.25,
                    currency="USD",
                    market="US",
                    position_side="LONG",
                    raw_code="US.AAPL",
                    currency_explicit=True,
                ),
            ),
            source="futu",
            source_snapshot_id="snap-offline-01",
            observed_at_utc="2026-06-10T04:00:00Z",
        )

    monkeypatch.setattr(FutuBalanceSyncService, "_fetch_portfolio", _fake_fetch_portfolio)

    # Finding 06: allow_empty_stock_snapshot=True without confirm=True returns 400 (never 503!) without calling provider
    r_empty_no_confirm = client.post(
        "/api/lynx/v1/accounts/lx/futu-sync",
        json={"allow_empty_stock_snapshot": True},
        headers=WRITE_HEADERS,
    )
    assert r_empty_no_confirm.status_code == 400
    assert r_empty_no_confirm.json()["error_code"] == "CONFIRMATION_REQUIRED"
    assert fetch_called == []

    # dry_run=False without confirm=True also returns 400 CONFIRMATION_REQUIRED
    r_write_no_confirm = client.post(
        "/api/lynx/v1/accounts/lx/futu-sync",
        json={"dry_run": False, "confirm": False},
        headers=WRITE_HEADERS,
    )
    assert r_write_no_confirm.status_code == 400
    assert r_write_no_confirm.json()["error_code"] == "CONFIRMATION_REQUIRED"
    assert fetch_called == []

    # Finding 05: real sync_portfolio preview returns lossless Decimal text for ALL financial numbers
    r_preview = client.post(
        "/api/lynx/v1/accounts/lx/futu-sync",
        json={},
        headers=WRITE_HEADERS,
    )
    assert r_preview.status_code == 200
    body = r_preview.json()
    assert body["success"] is True
    assert len(body["positions"]) == 1
    pos = body["positions"][0]
    assert pos["asset_id"] == "AAPL"
    assert pos["current_quantity"] == "12.345678901234"
    assert pos["current_avg_cost"] == "95.125"
    assert pos["target_quantity"] == "10"
    assert pos["target_avg_cost"] == "100.25"
    assert isinstance(pos["current_quantity"], str)
    assert isinstance(pos["target_quantity"], str)
    assert isinstance(pos["target_avg_cost"], str)
    assert body["cash_mmf"]["cash_observations"] == {"CNY": "1000.5", "USD": "250.25", "HKD": "0"}
    assert body["cash_mmf"]["items"][0]["target"] == "500.75"
    assert body["cash_mmf"]["items"][0]["projected_fields"]["quantity"] == "500.75"
    assert body["precision_boundary"]["local_ledger_source"] == "sqlite_decimal_text"

    # OM /api/v1/futu/holdings/sync preserves existing float output untouched
    om_resp = loopback_client.post(
        "/api/v1/futu/holdings/sync",
        json={"account": "lx", "dry_run": True},
    )
    assert om_resp.status_code == 200
    om_pos = om_resp.json()["positions"][0]
    assert isinstance(om_pos["target_quantity"], float)
    assert om_pos["target_quantity"] == 10.0
    assert om_pos["target_avg_cost"] == 100.25

    # Genuine backend provider error maps to 503 LYNX_SERVICE_UNAVAILABLE
    def _boom_fetch(_self, account: str):
        raise RuntimeError("OpenD connection refused")

    monkeypatch.setattr(FutuBalanceSyncService, "_fetch_portfolio", _boom_fetch)
    r_err = client.post("/api/lynx/v1/accounts/lx/futu-sync", json={}, headers=WRITE_HEADERS)
    assert r_err.status_code == 503
    assert r_err.json()["error_code"] == "LYNX_SERVICE_UNAVAILABLE"


def test_lynx_runtime_responses_conform_to_openapi_contract_snapshot(tmp_path, monkeypatch):
    """Finding 07: runtime 200/201/202/error responses must match contracts/lynx-api/v1.openapi.json."""
    root = Path(__file__).resolve().parents[1]
    openapi_doc = json.loads((root / "contracts" / "lynx-api" / "v1.openapi.json").read_text(encoding="utf-8"))
    schemas = openapi_doc["components"]["schemas"]

    def _resolve_schema(schema_obj: dict[str, Any]) -> dict[str, Any]:
        if "$ref" in schema_obj:
            ref_name = schema_obj["$ref"].rsplit("/", 1)[-1]
            return schemas[ref_name]
        return schema_obj

    def _assert_matches_openapi(method: str, path_template: str, response) -> dict[str, Any]:
        op = openapi_doc["paths"][path_template][method.lower()]
        status_key = str(response.status_code)
        assert status_key in op["responses"], (method, path_template, status_key)
        declared = op["responses"][status_key]
        assert "X-PM-Lynx-API-Version" in declared.get("headers", {})
        assert "Cache-Control" in declared.get("headers", {})
        assert response.headers.get("x-pm-lynx-api-version") == PM_LYNX_API_VERSION
        assert response.headers.get("cache-control") == "no-store"
        content = declared.get("content", {})
        assert "application/json" in content, (method, path_template, status_key, "missing JSON content")
        schema = _resolve_schema(content["application/json"]["schema"])
        payload = response.json()
        for req_field in schema.get("required", []):
            assert req_field in payload, (method, path_template, status_key, req_field, payload)
            prop = schema.get("properties", {}).get(req_field, {})
            if "const" in prop:
                assert payload[req_field] == prop["const"]
        return payload

    data_dir, storage, service, client, _ = _setup_lynx_env(tmp_path, monkeypatch)

    # 1. GET /health (200)
    _assert_matches_openapi("GET", "/api/lynx/v1/health", client.get("/api/lynx/v1/health", headers=READ_HEADERS))

    # 2. POST /accounts (201) & POST /groups (201)
    _assert_matches_openapi(
        "POST",
        "/api/lynx/v1/accounts",
        client.post("/api/lynx/v1/accounts", json={"account_id": "lx", "display_name": "LX"}, headers=WRITE_HEADERS),
    )
    _assert_matches_openapi(
        "POST",
        "/api/lynx/v1/groups",
        client.post("/api/lynx/v1/groups", json={"name": "Core", "account_ids": ["lx"]}, headers=WRITE_HEADERS),
    )

    # 3. POST /accounts/{account_id}/holdings (200 dry_run & 201 create)
    _assert_matches_openapi(
        "POST",
        "/api/lynx/v1/accounts/{account_id}/holdings",
        client.post(
            "/api/lynx/v1/accounts/lx/holdings",
            json={
                "broker": "平安证券",
                "asset_id": "600519",
                "asset_name": "贵州茅台",
                "asset_type": "a_stock",
                "quantity": "10",
                "currency": "CNY",
            },
            headers=WRITE_HEADERS,
        ),
    )
    _assert_matches_openapi(
        "POST",
        "/api/lynx/v1/accounts/{account_id}/holdings",
        client.post(
            "/api/lynx/v1/accounts/lx/holdings",
            json={
                "broker": "平安证券",
                "asset_id": "600519",
                "asset_name": "贵州茅台",
                "asset_type": "a_stock",
                "quantity": "10",
                "currency": "CNY",
                "dry_run": False,
                "confirm": True,
            },
            headers=WRITE_HEADERS,
        ),
    )

    # 4. POST /cash-flows (200 dry_run, 201 created+discovered, 202 pending_scan)
    _seed_final_nav(storage, "lx", date(2026, 5, 31), 10000.0, 1.0)
    _assert_matches_openapi(
        "POST",
        "/api/lynx/v1/cash-flows",
        client.post(
            "/api/lynx/v1/cash-flows",
            json={
                "account": "lx",
                "broker": "平安证券",
                "flow_date": "2026-06-01",
                "amount": "1000",
                "currency": "CNY",
            },
            headers=WRITE_HEADERS,
        ),
    )
    r_cf_201 = client.post(
        "/api/lynx/v1/cash-flows",
        json={
            "account": "lx",
            "broker": "平安证券",
            "flow_date": "2026-06-01",
            "amount": "1000",
            "currency": "CNY",
            "client_request_id": "req-oa-201",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_cf_201.status_code == 201
    cf_201_body = _assert_matches_openapi("POST", "/api/lynx/v1/cash-flows", r_cf_201)
    eff_id = cf_201_body["effect"]["effect_id"]

    # 5. POST /cash-flows/effects/{effect_id}/preview & confirm (200 apply mode must carry success=True!)
    r_prev = client.post(
        f"/api/lynx/v1/cash-flows/effects/{eff_id}/preview",
        json={"external_action": "apply_delta"},
        headers=WRITE_HEADERS,
    )
    assert r_prev.status_code == 200
    prev_body = _assert_matches_openapi("POST", "/api/lynx/v1/cash-flows/effects/{effect_id}/preview", r_prev)
    assert prev_body["success"] is True

    r_conf = client.post(
        f"/api/lynx/v1/cash-flows/effects/{eff_id}/confirm",
        json={"preview_hash": prev_body["preview_hash"], "confirm": True, "external_action": "apply_delta"},
        headers=WRITE_HEADERS,
    )
    assert r_conf.status_code == 200
    _assert_matches_openapi("POST", "/api/lynx/v1/cash-flows/effects/{effect_id}/confirm", r_conf)

    # 6. POST /cash-flows (202 pending_scan when discovery scan raises)
    from src.app.cash_flow_effect_service import CashFlowEffectService

    def _failing_scan(_self, *args, **kwargs):
        raise RuntimeError("transient scan failure")

    monkeypatch.setattr(CashFlowEffectService, "scan", _failing_scan)
    r_cf_202 = client.post(
        "/api/lynx/v1/cash-flows",
        json={
            "account": "lx",
            "broker": "平安证券",
            "flow_date": "2026-06-02",
            "amount": "200",
            "currency": "CNY",
            "client_request_id": "req-oa-202",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert r_cf_202.status_code == 202
    _assert_matches_openapi("POST", "/api/lynx/v1/cash-flows", r_cf_202)

    # 7. Error envelope (404)
    _assert_matches_openapi(
        "GET",
        "/api/lynx/v1/accounts/{account_id}/overview",
        client.get("/api/lynx/v1/accounts/missing/overview", headers=READ_HEADERS),
    )


def test_lynx_futu_sync_high_precision_diff_and_lossy_overwrite_conflict_status(tmp_path, monkeypatch):
    """Finding 05: exact Decimal diff in preview + 409 on lossy float overwrite (cost changed & unchanged), OM intact."""
    from decimal import Decimal

    from src.app.futu_balance_sync_service import (
        FutuBalanceSyncService,
        FutuPortfolioSnapshot,
        FutuPositionSnapshot,
    )

    _, storage, _, client, loopback_client = _setup_lynx_env(tmp_path, monkeypatch)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="futu_opend")

    # Scenario A: 100000.000000000001 (cost 95.12) vs upstream 100000 (cost 95.13)
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type="us_stock",
        quantity="100000.000000000001",
        currency="USD",
        avg_cost="95.12",
        data_source="futu_sync",
    )

    def _snapshot_cost_changed(_self, account: str) -> FutuPortfolioSnapshot:
        return FutuPortfolioSnapshot(
            cash_by_currency={"CNY": 1000.0, "USD": 250.0, "HKD": 0.0},
            mmf=500.0,
            positions=(
                FutuPositionSnapshot(
                    asset_id="AAPL",
                    asset_name="Apple",
                    security_type="STOCK",
                    quantity=100000.0,
                    average_cost=95.13,
                    currency="USD",
                    market="US",
                    position_side="LONG",
                    raw_code="US.AAPL",
                    currency_explicit=True,
                ),
            ),
            source="futu",
            source_snapshot_id="snap-prec-a",
            observed_at_utc="2026-06-10T04:00:00Z",
        )

    monkeypatch.setattr(FutuBalanceSyncService, "_fetch_portfolio", _snapshot_cost_changed)

    r_prev_a = client.post("/api/lynx/v1/accounts/lx/futu-sync", json={}, headers=WRITE_HEADERS)
    assert r_prev_a.status_code == 200
    body_a = r_prev_a.json()
    assert body_a["success"] is True
    assert body_a["can_confirm"] is False
    assert len(body_a["precision_conflicts"]) == 1
    assert body_a["precision_conflicts"][0]["asset_id"] == "AAPL"
    assert body_a["precision_conflicts"][0]["fields"] == ["quantity"]
    pos_a = body_a["positions"][0]
    assert pos_a["action"] == "update"
    assert pos_a["current_quantity"] == "100000.000000000001"
    assert pos_a["target_quantity"] == "100000"
    assert pos_a["quantity_changed"] is True
    assert pos_a["current_avg_cost"] == "95.12"
    assert pos_a["target_avg_cost"] == "95.13"
    assert pos_a["cost_changed"] is True
    assert pos_a["precision_conflict"] is True
    assert pos_a["conflict_fields"] == ["quantity"]
    assert body_a["summary"]["quantity_changed"] == 1
    assert body_a["summary"]["cost_changed"] == 1
    assert body_a["summary"]["precision_conflicts"] == 1

    # Confirm returns 409 LOSSY_PRECISION_OVERWRITE (never 503!) and preserves exact SQLite row untouched
    r_conf_a = client.post(
        "/api/lynx/v1/accounts/lx/futu-sync",
        json={"dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_conf_a.status_code == 409
    err_a = r_conf_a.json()
    assert err_a["success"] is False
    assert err_a["error_code"] == "LOSSY_PRECISION_OVERWRITE"
    assert err_a["details"]["partial_write_possible"] is False
    assert err_a["details"]["precision_conflicts"][0]["asset_id"] == "AAPL"
    row_a = storage.holdings.list_holding_decimal_rows(account="lx", broker="富途")[0]
    assert row_a["quantity"] == Decimal("100000.000000000001")
    assert row_a["avg_cost"] == Decimal("95.12")

    # OM /api/v1/futu/holdings/sync keeps existing float output & error contract untouched
    om_prev = loopback_client.post(
        "/api/v1/futu/holdings/sync",
        json={"account": "lx", "dry_run": True},
    )
    assert om_prev.status_code == 200
    assert isinstance(om_prev.json()["positions"][0]["target_quantity"], float)
    assert om_prev.json()["positions"][0]["target_quantity"] == 100000.0
    assert om_prev.json()["positions"][0]["target_avg_cost"] == 95.13

    # Scenario B: 123456.123456789012 (cost 95.12) vs upstream 123456.12345678901 (same cost 95.12)
    storage.accounts.create_account(account_id="lx2", display_name="LX2", sync_mode="futu_opend")
    storage.holdings.create_holding_decimal(
        account="lx2",
        broker="富途",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type="us_stock",
        quantity="123456.123456789012",
        currency="USD",
        avg_cost="95.12",
        data_source="futu_sync",
    )

    def _snapshot_same_cost(_self, account: str) -> FutuPortfolioSnapshot:
        return FutuPortfolioSnapshot(
            cash_by_currency={"CNY": 1000.0, "USD": 250.0, "HKD": 0.0},
            mmf=500.0,
            positions=(
                FutuPositionSnapshot(
                    asset_id="AAPL",
                    asset_name="Apple",
                    security_type="STOCK",
                    quantity=123456.12345678901,
                    average_cost=95.12,
                    currency="USD",
                    market="US",
                    position_side="LONG",
                    raw_code="US.AAPL",
                    currency_explicit=True,
                ),
            ),
            source="futu",
            source_snapshot_id="snap-prec-b",
            observed_at_utc="2026-06-10T04:00:00Z",
        )

    monkeypatch.setattr(FutuBalanceSyncService, "_fetch_portfolio", _snapshot_same_cost)

    r_prev_b = client.post("/api/lynx/v1/accounts/lx2/futu-sync", json={}, headers=WRITE_HEADERS)
    assert r_prev_b.status_code == 200
    body_b = r_prev_b.json()
    assert body_b["can_confirm"] is False
    pos_b = body_b["positions"][0]
    assert pos_b["action"] == "update"
    assert pos_b["current_quantity"] == "123456.123456789012"
    assert pos_b["target_quantity"] == "123456.123456789"
    assert pos_b["quantity_changed"] is True
    assert pos_b["cost_changed"] is False
    assert pos_b["precision_conflict"] is True
    assert pos_b["conflict_fields"] == ["quantity"]

    r_conf_b = client.post(
        "/api/lynx/v1/accounts/lx2/futu-sync",
        json={"dry_run": False, "confirm": True},
        headers=WRITE_HEADERS,
    )
    assert r_conf_b.status_code == 409
    assert r_conf_b.json()["error_code"] == "LOSSY_PRECISION_OVERWRITE"
    row_b = storage.holdings.list_holding_decimal_rows(account="lx2", broker="富途")[0]
    assert row_b["quantity"] == Decimal("123456.123456789012")
    assert row_b["avg_cost"] == Decimal("95.12")


def test_readonly_gets_and_dry_run_previews_preserve_restored_delete_mode_effects_db_sha256(
    tmp_path,
    monkeypatch,
):
    """Finding 10: after restoring a DELETE-journal-mode consistent backup, all GETs & dry_run previews are zero-write."""
    from src.storage.sqlite.backup import backup_consistent_recovery, restore_consistent_recovery

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    src_data_dir, src_storage, _, src_client, _ = _setup_lynx_env(seed_dir, monkeypatch)
    src_storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="manual")
    group_res = src_client.post(
        "/api/lynx/v1/groups",
        json={"name": "Main", "group_id": "main", "account_ids": ["lx"]},
        headers=WRITE_HEADERS,
    )
    assert group_res.status_code == 201
    created_holding = src_storage.holdings.create_holding_decimal(
        account="lx",
        broker="平安证券",
        asset_id="600519",
        asset_name="贵州茅台",
        asset_type="a_stock",
        quantity="10",
        currency="CNY",
        avg_cost="1500",
        data_source="manual",
    )
    holding_rid = created_holding["record_id"]
    _seed_final_nav(src_storage, "lx", date(2026, 5, 31), 15000.0, 1.0)
    cf_res = src_client.post(
        "/api/lynx/v1/cash-flows",
        json={
            "account": "lx",
            "broker": "平安证券",
            "flow_date": "2026-06-01",
            "amount": "100",
            "currency": "USD",
            "exchange_rate": "7.20",
            "rate_date": "2026-06-01",
            "rate_source": "bank:wire-slip-1",
            "exchange_rate_evidence_type": "manual_supplement",
            "client_request_id": "seed-delete-mode-cf",
            "dry_run": False,
            "confirm": True,
        },
        headers=WRITE_HEADERS,
    )
    assert cf_res.status_code == 201
    cf_rid = cf_res.json()["record_id"]
    eff_id = cf_res.json()["effect"]["effect_id"]

    # Create a consistent recovery backup (converts all 3 DBs to DELETE journal mode)
    bundle_dir = tmp_path / "recovery_bundle"
    backup_res = backup_consistent_recovery(
        out_dir=bundle_dir,
        data_dir=src_data_dir,
        quiesce_mode="maintenance",
    )
    assert backup_res["success"] is True

    routes_to_verify: list[tuple[str, str, dict[str, Any] | None, dict[str, str], set[int]]] = [
        ("GET", "/api/lynx/v1/health", None, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/accounts", None, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/groups", None, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/accounts/lx/overview", None, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/accounts/lx/nav", None, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/accounts/lx/distribution", None, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/accounts/lx/holdings", None, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/groups/main/overview", None, READ_HEADERS, {200}),
        ("POST", "/api/lynx/v1/groups/adhoc/overview", {"account_ids": ["lx"]}, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/cash-flows", None, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/cash-flows/effects", None, READ_HEADERS, {200}),
        ("GET", "/api/lynx/v1/status/sync-and-gaps", None, READ_HEADERS, {200}),
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings",
            {
                "broker": "平安证券",
                "asset_id": "000858",
                "asset_name": "五粮液",
                "asset_type": "a_stock",
                "quantity": "5",
                "currency": "CNY",
            },
            WRITE_HEADERS,
            {200},
        ),
        (
            "PATCH",
            f"/api/lynx/v1/holdings/{holding_rid}",
            {"expected_row_version": 1, "quantity": "12"},
            WRITE_HEADERS,
            {200},
        ),
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings/batch-snapshot",
            {
                "broker": "平安证券",
                "snapshot_as_of": "2026-06-10",
                "items": [
                    {
                        "asset_id": "600519",
                        "asset_name": "贵州茅台",
                        "asset_type": "a_stock",
                        "quantity": "11",
                        "currency": "CNY",
                    }
                ],
            },
            WRITE_HEADERS,
            {200},
        ),
        (
            "POST",
            "/api/lynx/v1/cash-flows",
            {
                "account": "lx",
                "broker": "平安证券",
                "flow_date": "2026-06-05",
                "amount": "500",
                "currency": "CNY",
            },
            WRITE_HEADERS,
            {200},
        ),
        (
            "POST",
            f"/api/lynx/v1/cash-flows/{cf_rid}/fx-confirm",
            {
                "exchange_rate": "7.20",
                "rate_date": "2026-06-01",
                "rate_source": "bank:wire-slip-1",
                "exchange_rate_evidence_type": "manual_supplement",
            },
            WRITE_HEADERS,
            {200},
        ),
        (
            "POST",
            f"/api/lynx/v1/cash-flows/effects/{eff_id}/recover",
            {},
            WRITE_HEADERS,
            {200, 409},
        ),
    ]

    for idx, (method, path, body, headers, expected_statuses) in enumerate(routes_to_verify):
        restored_dir = tmp_path / f"restored_{idx}"
        restore_res = restore_consistent_recovery(
            from_dir=bundle_dir,
            target_data_dir=restored_dir,
            verify_only=False,
            confirm=True,
        )
        assert restore_res["success"] is True

        cfg_file = tmp_path / f"cfg_{idx}.yaml"
        cfg_file.write_text(
            (
                f"data:\n  dir: {restored_dir}\n"
                "storage:\n  backend: sqlite\n"
                "notifications:\n  feishu:\n    enabled: false\n"
                "cash_flow:\n  effects:\n    cutover_date: '2026-01-01'\n"
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg_file))
        monkeypatch.setenv("PM_DATA_DIR", str(restored_dir))
        monkeypatch.setattr(config, "_cached_config", None)

        effects_path = restored_dir / "cash_flow_effects.sqlite3"
        portfolio_path = restored_dir / "portfolio.sqlite3"
        op_path = restored_dir / "pm_operation_state.sqlite3"

        # Verify restored effects DB starts in DELETE journal mode (SQLite header bytes 18..19 == 01 01)
        effects_bytes_before = effects_path.read_bytes()
        assert effects_bytes_before[18:20] == b"\x01\x01"
        effects_sha_before = hashlib.sha256(effects_bytes_before).hexdigest()
        portfolio_sha_before = hashlib.sha256(portfolio_path.read_bytes()).hexdigest()
        op_sha_before = hashlib.sha256(op_path.read_bytes()).hexdigest()

        storage = SqliteStorage(db_path=portfolio_path, data_dir=restored_dir)
        fetcher = _StaticPriceFetcher(
            quotes={"600519": {"price": "1500.00", "cny_price": "1500.00"}},
            fx_rates={"USDCNY": "7.20", "HKDCNY": "0.92"},
        )
        service = PortfolioService(storage=storage, price_fetcher=fetcher)
        auth_cfg = LynxAuthConfig(
            write_tokens=(WRITE_TOKEN,),
            read_tokens=(READ_TOKEN,),
            allowed_cidrs=("127.0.0.1/32", "::1/128", "100.64.0.0/10"),
        )
        app = create_app(service=service, lynx_auth_config=auth_cfg)
        client = TestClient(app, client=("100.64.0.10", 50000))

        # Re-verify service construction itself performed zero writes on all 3 DBs
        assert hashlib.sha256(effects_path.read_bytes()).hexdigest() == effects_sha_before
        assert hashlib.sha256(portfolio_path.read_bytes()).hexdigest() == portfolio_sha_before
        assert hashlib.sha256(op_path.read_bytes()).hexdigest() == op_sha_before
        files_before = sorted(p.relative_to(restored_dir).as_posix() for p in restored_dir.rglob("*"))

        resp = client.request(method, path, json=body, headers=headers)
        assert resp.status_code in expected_statuses, (method, path, resp.status_code, resp.text)

        effects_bytes_after = effects_path.read_bytes()
        assert effects_bytes_after[18:20] == b"\x01\x01", f"{method} {path} flipped effects DB out of DELETE mode"
        assert hashlib.sha256(effects_bytes_after).hexdigest() == effects_sha_before, (
            f"{method} {path} modified cash_flow_effects.sqlite3"
        )
        assert hashlib.sha256(portfolio_path.read_bytes()).hexdigest() == portfolio_sha_before, (
            f"{method} {path} modified portfolio.sqlite3"
        )
        assert hashlib.sha256(op_path.read_bytes()).hexdigest() == op_sha_before, (
            f"{method} {path} modified pm_operation_state.sqlite3"
        )
        assert not (restored_dir / "cash_flow_effects.sqlite3-wal").exists()
        files_after = sorted(p.relative_to(restored_dir).as_posix() for p in restored_dir.rglob("*"))
        assert files_after == files_before, f"{method} {path} created/removed files in restored_dir"
