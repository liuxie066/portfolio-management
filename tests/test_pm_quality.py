from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import yaml
import pytest

from src import config
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.quality.artifact import QualityArtifactStore
from src.app.quality.evidence import valuation_quality_evidence
from src.app.quality.policy import assert_official_nav_write_allowed, nav_gate
from src.app.quality.service import PMQualityService


@pytest.fixture(autouse=True)
def _restore_config_cache():
    yield
    config.reload_config()


def _configure(monkeypatch, tmp_path: Path, *, onboarded: bool = False) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "data": {"dir": str(tmp_path / "data")},
                "quality": {"onboarded": onboarded},
                "futu": {
                    "profiles": {
                        "lx": {
                            "host": "127.0.0.1",
                            "port": 11111,
                            "acc_id": 123456,
                            "trd_env": "REAL",
                            "trd_market": "US",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(config.CONFIG_FILE_ENV, str(path))
    config.reload_config()


def _receipt(
    *,
    cost_status: str = "trusted",
    cash_status: str = "trusted",
    mmf_status: str = "trusted",
    observed_at_utc: str = "2026-07-26T01:00:00Z",
    success: bool = True,
    refresh_cache: bool = True,
    account_verified: bool = True,
    pagination_complete: bool = True,
):
    settings = config.get_futu_account_settings("lx")
    return {
        "schema_version": "pm.futu_sync_receipt.v1",
        "sync_run_id": "sync-001",
        "account": "lx",
        "source_snapshot_id": "snapshot-redacted-001",
        "source_metadata": {
            "provider": "futu-openapi",
            "source_snapshot_id": "snapshot-redacted-001",
            "observed_at_utc": observed_at_utc,
            "account_fingerprint": settings["account_fingerprint"],
            "profile_fingerprint": settings["profile_fingerprint"],
            "trd_env": "REAL",
            "trd_market": "US",
            "cash": {
                "mode": "per_currency",
                "present": True,
                "source_fields": {
                    "CNY": "cn_cash",
                    "USD": "us_cash",
                    "HKD": "hk_cash",
                },
                "present_by_currency": {
                    "CNY": True,
                    "USD": True,
                    "HKD": True,
                },
            },
            "fund_mmf": {"present": True, "source_field": "fund_assets"},
            "refresh_cache": refresh_cache,
            "account_verified": account_verified,
            "pagination_complete": pagination_complete,
            "position_snapshot_included": True,
            "position_count": 1,
            "payload_sha256": "0" * 64,
        },
        "stages": {
            "positions": {"status": "succeeded"},
            "securities_cash": {"status": "succeeded"},
            "fund_mmf": {"status": "succeeded"},
            "pending_asset": {"status": "succeeded"},
        },
        "success": success,
        "holdings_digest_version": "pm.futu_holdings_digest.v3",
        "partial_write_possible": False,
        "reconciliation": {
            "status": "trusted" if {cost_status, cash_status, mmf_status} == {"trusted"} else "untrusted",
            "datasets": {
                "pm.holdings_quantity": {"status": "trusted", "reason_code": "MATCH"},
                "pm.pending_asset": {"status": "trusted"},
                "pm.total_assets": {"status": "trusted"},
                "pm.cost_basis": {"status": cost_status, "reason_code": "MATCH" if cost_status == "trusted" else "MISMATCH"},
                "pm.cash_aggregate": {
                    "status": cash_status,
                    "reason_code": (
                        "AGGREGATE_CASH_STRUCTURALLY_VALID"
                        if cash_status == "trusted"
                        else "AGGREGATE_CASH_INVALID"
                    ),
                },
                "pm.fund_mmf": {"status": mmf_status, "reason_code": "MATCH" if mmf_status == "trusted" else "MISSING"},
            }
        },
    }


def _final_nav(*, include_finality: bool = True, price_status: str = "trusted", fx_status: str = "trusted"):
    details = {
        "valuation_quality": {
            "observed_at_utc": "2026-07-26T01:05:00Z",
            "prices": {"status": price_status},
            "fx": {"status": fx_status},
        }
    }
    if include_finality:
        details["finality"] = {
            "version": 1,
            "status": "final",
            "nav_date": "2026-07-26",
            "valuation_as_of": "2026-07-26T01:05:00Z",
            "writer": "daily-nav-job",
            "write_reason": "canonical_daily_nav_job",
            "run_id": "nav-run-001",
        }
    return SimpleNamespace(date=date(2026, 7, 26), details=details)


def _publish_receipt(store: FutuSyncEvidenceStore, receipt: dict) -> None:
    store.save("lx", receipt["sync_run_id"], receipt)


def test_valuation_evidence_separates_missing_stale_price_and_fx_fact_time():
    valuation = SimpleNamespace(
        holdings=[
            SimpleNamespace(asset_id="NVDA", quantity=1, asset_type="STOCK", currency="USD"),
            SimpleNamespace(asset_id="CNY-CASH", quantity=100, asset_type="CASH", currency="CNY"),
        ],
        price_evidence={
            "NVDA": {
                "price": 100,
                "cny_price": 720,
                "currency": "USD",
                "exchange_rate": 7.2,
                "source": "cache_fallback",
            }
        },
    )

    evidence = valuation_quality_evidence(valuation)

    assert evidence["prices"]["status"] == "partial"
    assert evidence["prices"]["stale_codes"] == ["NVDA"]
    assert evidence["prices"]["missing_codes"] == []
    assert evidence["fx"]["status"] == "unavailable"
    assert evidence["fx"]["missing_fact_time_codes"] == ["NVDA"]


def test_cost_basis_does_not_block_nav_but_cash_or_mmf_does():
    required = {
        "pm.account_mapping": {"status": "trusted"},
        "pm.holdings_quantity": {"status": "trusted"},
        "pm.cash_aggregate": {"status": "trusted"},
        "pm.fund_mmf": {"status": "trusted"},
        "pm.pending_asset": {"status": "trusted"},
        "pm.total_assets": {"status": "trusted"},
        "pm.prices": {"status": "trusted"},
        "pm.fx": {"status": "trusted"},
        "pm.cost_basis": {"status": "untrusted"},
    }
    assert nav_gate(required, finality_eligible=True, finality_reason="eligible")["status"] == "trusted"

    required["pm.fund_mmf"]["status"] = "unavailable"
    decision = nav_gate(required, finality_eligible=True, finality_reason="eligible")
    assert decision["status"] == "untrusted"
    assert decision["blocked_by"] == ["pm.fund_mmf"]


def test_pm_quality_payload_validates_and_is_dataset_scoped(monkeypatch, tmp_path: Path):
    _configure(monkeypatch, tmp_path)
    receipt_store = FutuSyncEvidenceStore(tmp_path / "receipts")
    _publish_receipt(receipt_store, _receipt())
    storage = SimpleNamespace(
        get_nav_history=lambda _account, days, fresh: [_final_nav()],
        audit_nav_history_duplicates=lambda account: {
            "success": True,
            "duplicate_group_count": 0,
        },
    )
    service = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=QualityArtifactStore(tmp_path / "status.json"),
        instance_id="pm-test",
        now_fn=lambda: datetime(2026, 7, 26, 10, tzinfo=UTC),
    )

    payload = service.refresh(accounts=["lx"])
    datasets = {item["dataset_id"]: item for item in payload["datasets"]}

    assert datasets["pm.cost_basis"]["status"] == "trusted"
    assert datasets["pm.nav"]["status"] == "trusted"
    assert datasets["pm.nav"]["blocked_by"] == []
    check_ids = {
        check["check_id"]
        for dataset in payload["datasets"]
        for check in dataset["checks"]
    }
    assert check_ids >= {
        "PM-ACC-001",
        "PM-SRC-001",
        "PM-SRC-002",
        "PM-POS-001",
        "PM-POS-002",
        "PM-COST-001",
        "PM-CASH-001",
        "PM-CASH-002",
        "PM-MMF-001",
        "PM-CASHLIKE-001",
        "PM-SYNC-001",
        "PM-SYNC-002",
        "PM-SYNC-003",
        "PM-PRICE-001",
        "PM-FX-001",
        "PM-NAV-001",
        "PM-NAV-002",
    }
    assert service.read_published() == payload
    assert QualityArtifactStore(tmp_path / "status.json").read() == payload
    assert payload["runtime"]["status"] == "healthy"
    runtime_checks = {item["check_id"]: item for item in payload["runtime"]["checks"]}
    assert runtime_checks["RT-PM-002"]["status"] == "pass"
    assert runtime_checks["RT-PM-003"]["status"] == "pass"
    assert datasets["pm.futu_snapshot"]["freshness"]["status"] == "fresh"
    assert datasets["pm.futu_snapshot"]["source_snapshots"][0]["payload_sha256"] == "0" * 64


def test_pm_quality_finality_and_partial_write_fail_closed(monkeypatch, tmp_path: Path):
    _configure(monkeypatch, tmp_path)
    receipt_store = FutuSyncEvidenceStore(tmp_path / "receipts")
    _publish_receipt(receipt_store, _receipt(cash_status="trusted", mmf_status="unavailable"))
    storage = SimpleNamespace(
        get_nav_history=lambda _account, days, fresh: [_final_nav(include_finality=False)],
        audit_nav_history_duplicates=lambda account: {
            "success": True,
            "duplicate_group_count": 0,
        },
    )

    payload = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=QualityArtifactStore(tmp_path / "status.json"),
        now_fn=lambda: datetime(2026, 7, 26, 10, tzinfo=UTC),
    ).build(accounts=["lx"])
    datasets = {item["dataset_id"]: item for item in payload["datasets"]}

    assert datasets["pm.cash_aggregate"]["status"] == "trusted"
    assert datasets["pm.fund_mmf"]["status"] == "unavailable"
    assert datasets["pm.cash_like_assets"]["status"] == "partial"
    assert datasets["pm.nav"]["status"] == "untrusted"
    assert "pm.fund_mmf" in datasets["pm.nav"]["blocked_by"]
    assert "nav_finality:missing_finality" in datasets["pm.nav"]["blocked_by"]


def test_onboarded_nav_write_gate_uses_local_receipt_not_hub(monkeypatch, tmp_path: Path):
    _configure(monkeypatch, tmp_path, onboarded=True)
    store = FutuSyncEvidenceStore(tmp_path / "receipts")
    _publish_receipt(store, _receipt(cost_status="untrusted"))
    quality = {
        "prices": {"status": "trusted"},
        "fx": {"status": "trusted"},
    }

    assert_official_nav_write_allowed(
        account="lx",
        valuation_quality=quality,
        receipt_store=store,
        now=datetime(2026, 7, 26, 10, tzinfo=UTC),
    )

    _publish_receipt(store, _receipt(cash_status="untrusted"))
    try:
        assert_official_nav_write_allowed(
            account="lx",
            valuation_quality=quality,
            receipt_store=store,
            now=datetime(2026, 7, 26, 10, tzinfo=UTC),
        )
    except ValueError as exc:
        assert "pm.cash_aggregate" in str(exc)
    else:
        raise AssertionError("expected the onboarded NAV gate to fail closed")


def test_old_per_currency_cash_receipt_does_not_alias_aggregate_evidence(
    monkeypatch,
    tmp_path: Path,
):
    _configure(monkeypatch, tmp_path, onboarded=True)
    store = FutuSyncEvidenceStore(tmp_path / "receipts")
    old_receipt = _receipt()
    old_receipt["sync_run_id"] = "sync-old-cash-contract"
    aggregate = old_receipt["reconciliation"]["datasets"].pop(
        "pm.cash_aggregate"
    )
    old_receipt["reconciliation"]["datasets"]["pm.securities_cash"] = aggregate
    _publish_receipt(store, old_receipt)

    with pytest.raises(ValueError, match="pm.cash_aggregate"):
        assert_official_nav_write_allowed(
            account="lx",
            valuation_quality={
                "prices": {"status": "trusted"},
                "fx": {"status": "trusted"},
            },
            receipt_store=store,
            now=datetime(2026, 7, 26, 10, tzinfo=UTC),
        )


def test_stale_sync_receipt_marks_runtime_and_dependent_datasets_unavailable(
    monkeypatch,
    tmp_path: Path,
):
    _configure(monkeypatch, tmp_path)
    receipt_store = FutuSyncEvidenceStore(tmp_path / "receipts")
    _publish_receipt(receipt_store, _receipt())
    storage = SimpleNamespace(
        get_nav_history=lambda _account, days, fresh: [_final_nav()],
        audit_nav_history_duplicates=lambda account: {
            "success": True,
            "duplicate_group_count": 0,
        },
    )

    payload = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=QualityArtifactStore(tmp_path / "status.json"),
        now_fn=lambda: datetime(2026, 7, 27, 0, 26, tzinfo=UTC),
    ).build(accounts=["lx"])
    datasets = {item["dataset_id"]: item for item in payload["datasets"]}
    runtime_checks = {item["check_id"]: item for item in payload["runtime"]["checks"]}

    assert payload["runtime"]["status"] == "unhealthy"
    assert runtime_checks["RT-PM-002"]["reason_code"] == "SYNC_RECEIPT_STALE"
    assert runtime_checks["RT-PM-003"]["reason_code"] == "SYNC_RECEIPT_STALE"
    for dataset_id in (
        "pm.futu_snapshot",
        "pm.futu_sync",
        "pm.holdings_quantity",
        "pm.cost_basis",
        "pm.cash_aggregate",
        "pm.fund_mmf",
    ):
        assert datasets[dataset_id]["status"] == "unavailable"
        assert datasets[dataset_id]["freshness"]["status"] == "stale"
        assert datasets[dataset_id]["freshness"]["expected_by_utc"] == "2026-07-27T00:25:00Z"
    assert datasets["pm.nav"]["status"] == "untrusted"


def test_current_window_grace_keeps_previous_completed_window_current(
    monkeypatch,
    tmp_path: Path,
):
    _configure(monkeypatch, tmp_path)
    receipt_store = FutuSyncEvidenceStore(tmp_path / "receipts")
    _publish_receipt(receipt_store, _receipt())
    storage = SimpleNamespace(
        get_nav_history=lambda _account, days, fresh: [_final_nav()],
        audit_nav_history_duplicates=lambda account: {
            "success": True,
            "duplicate_group_count": 0,
        },
    )

    payload = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=QualityArtifactStore(tmp_path / "status.json"),
        now_fn=lambda: datetime(2026, 7, 27, 0, 20, tzinfo=UTC),
    ).build(accounts=["lx"])

    assert payload["runtime"]["status"] == "healthy"
    assert all(item["status"] == "pass" for item in payload["runtime"]["checks"])


def test_current_failed_sync_and_incomplete_opend_evidence_are_independent(
    monkeypatch,
    tmp_path: Path,
):
    _configure(monkeypatch, tmp_path)
    receipt_store = FutuSyncEvidenceStore(tmp_path / "receipts")
    failed = _receipt(
        observed_at_utc="2026-07-27T00:30:00Z",
        success=False,
    )
    failed["stages"]["fund_mmf"] = {"status": "failed"}
    _publish_receipt(receipt_store, failed)
    storage = SimpleNamespace(
        get_nav_history=lambda _account, days, fresh: [_final_nav()],
        audit_nav_history_duplicates=lambda account: {
            "success": True,
            "duplicate_group_count": 0,
        },
    )

    payload = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=QualityArtifactStore(tmp_path / "status.json"),
        now_fn=lambda: datetime(2026, 7, 27, 1, 0, tzinfo=UTC),
    ).build(accounts=["lx"])
    checks = {item["check_id"]: item for item in payload["runtime"]["checks"]}

    assert checks["RT-PM-002"]["status"] == "fail"
    assert checks["RT-PM-002"]["reason_code"] == "PM_SYNC_WINDOW_FAILED"
    assert checks["RT-PM-003"]["status"] == "pass"

    invalid = _receipt(
        observed_at_utc="2026-07-27T00:30:00Z",
        refresh_cache=False,
    )
    _publish_receipt(receipt_store, invalid)
    payload = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=QualityArtifactStore(tmp_path / "status.json"),
        now_fn=lambda: datetime(2026, 7, 27, 1, 0, tzinfo=UTC),
    ).build(accounts=["lx"])
    checks = {item["check_id"]: item for item in payload["runtime"]["checks"]}
    datasets = {item["dataset_id"]: item for item in payload["datasets"]}

    assert checks["RT-PM-002"]["status"] == "pass"
    assert checks["RT-PM-003"]["reason_code"] == "PM_OPEND_EVIDENCE_INCOMPLETE"
    assert datasets["pm.futu_snapshot"]["status"] == "unavailable"


def test_onboarded_nav_gate_rejects_stale_receipt(monkeypatch, tmp_path: Path):
    _configure(monkeypatch, tmp_path, onboarded=True)
    store = FutuSyncEvidenceStore(tmp_path / "receipts")
    _publish_receipt(store, _receipt())

    with pytest.raises(ValueError, match="pm.holdings_quantity"):
        assert_official_nav_write_allowed(
            account="lx",
            valuation_quality={
                "prices": {"status": "trusted"},
                "fx": {"status": "trusted"},
            },
            receipt_store=store,
            now=datetime(2026, 7, 27, 0, 26, tzinfo=UTC),
        )


def test_duplicate_account_mapping_blocks_every_colliding_account(
    monkeypatch,
    tmp_path: Path,
):
    path = tmp_path / "config.yaml"
    shared = {
        "host": "127.0.0.1",
        "port": 11111,
        "acc_id": 123456,
        "trd_env": "REAL",
        "trd_market": "US",
    }
    path.write_text(
        yaml.safe_dump(
            {
                "data": {"dir": str(tmp_path / "data")},
                "quality": {"accounts": ["lx", "sy"]},
                "futu": {
                    "profiles": {
                        "lx": shared,
                        "sy": dict(shared),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(config.CONFIG_FILE_ENV, str(path))
    config.reload_config()
    storage = SimpleNamespace(
        get_nav_history=lambda _account, days, fresh: [],
        audit_nav_history_duplicates=lambda account: {
            "success": True,
            "duplicate_group_count": 0,
        },
    )

    payload = PMQualityService(
        storage,
        receipt_store=FutuSyncEvidenceStore(tmp_path / "receipts"),
        artifact_store=QualityArtifactStore(tmp_path / "status.json"),
        now_fn=lambda: datetime(2026, 7, 27, 1, 0, tzinfo=UTC),
    ).build(accounts=["lx", "sy"])
    mappings = [
        item for item in payload["datasets"] if item["dataset_id"] == "pm.account_mapping"
    ]

    assert {item["scope"]["account"] for item in mappings} == {"lx", "sy"}
    assert all(item["status"] == "unavailable" for item in mappings)
    assert all(item["reason_codes"] == ["ACCOUNT_MAPPING_DUPLICATE"] for item in mappings)
    assert payload["runtime"]["status"] == "unhealthy"


@pytest.mark.parametrize("snapshot_details", [
    {"snapshot_persisted": False, "snapshot_status": "prepared"},
    {"snapshot_persisted": False, "snapshot_status": "failed"},
    {"snapshot_status": "failed"},
])
def test_quality_fresh_nav_rejects_incomplete_snapshot_and_changed_price_evidence(monkeypatch, tmp_path, snapshot_details):
    from src.feishu_storage import FeishuStorage
    from src.local_cache import LocalNavIndexCache

    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr("src.time_utils.bj_today", lambda: date(2026, 7, 26))
    receipt_store = FutuSyncEvidenceStore(tmp_path / "receipts")
    _publish_receipt(receipt_store, _receipt())
    nav = _final_nav()
    row = {"record_id": "nav", "fields": {"account": "lx", "date": nav.date.isoformat(), "total_value": 100,
           "shares": 100, "nav": 1, "details": nav.details}}
    fail = False
    calls = []
    def list_records(table, **kwargs):
        assert table == "nav_history"
        calls.append(kwargs)
        if fail:
            raise RuntimeError("canonical NAV unavailable")
        return [row]
    storage = FeishuStorage(client=SimpleNamespace(list_records=list_records),
                            local_nav_index_cache=LocalNavIndexCache(tmp_path / "nav.json"))
    service = PMQualityService(storage, receipt_store=receipt_store, artifact_store=QualityArtifactStore(tmp_path / "status.json"),
                               instance_id="pm-test", now_fn=lambda: datetime(2026, 7, 26, 10, tzinfo=UTC))
    def build():
        return {item["dataset_id"]: item for item in service.build(accounts=["lx"])["datasets"]}
    assert build()["pm.nav"]["status"] == "trusted"  # legacy final without snapshot markers
    row["fields"]["details"] = {**nav.details, **snapshot_details}
    result = build()
    assert result["pm.nav"]["status"] == "untrusted"
    assert "nav_finality:snapshot_incomplete" in result["pm.nav"]["blocked_by"]
    row["fields"]["details"] = _final_nav(price_status="partial").details
    result = build()
    assert result["pm.prices"]["status"] == "partial"
    assert result["pm.nav"]["status"] == "untrusted"
    fail = True
    result = build()
    assert result["pm.prices"]["status"] == "unavailable"
    assert result["pm.nav"]["status"] != "trusted"
    assert len(calls) == 8  # one fresh valuation read plus the independent duplicate audit


@pytest.mark.parametrize("snapshot_status", [[], {}, "planned", "unknown", ""])
def test_finality_rejects_explicit_unrecognized_snapshot_marker(snapshot_status):
    from src.app.nav_finality import evaluate_nav_finality
    nav = _final_nav()
    nav.details["snapshot_status"] = snapshot_status
    decision = evaluate_nav_finality(nav.details, target_date=nav.date)
    assert not decision.eligible
    assert decision.reason == "snapshot_incomplete"


def test_nav_rejects_pending_or_total_failure_even_when_cash_and_mmf_match(monkeypatch, tmp_path):
    import pytest

    _configure(monkeypatch, tmp_path, onboarded=True)
    store = FutuSyncEvidenceStore(tmp_path / "receipts")
    for key in ("pm.pending_asset", "pm.total_assets"):
        for state in ("untrusted", "unavailable", None):
            receipt = _receipt()
            if state:
                receipt["reconciliation"]["datasets"][key] = {"status": state}
            else:
                del receipt["reconciliation"]["datasets"][key]
            _publish_receipt(store, receipt)
            with pytest.raises(ValueError, match=key):
                assert_official_nav_write_allowed(account="lx", receipt_store=store,
                    valuation_quality={"prices": {"status": "trusted"}, "fx": {"status": "trusted"}},
                    now=datetime(2026, 7, 26, 10, tzinfo=UTC))


def test_old_cost_receipt_is_not_upgraded_but_cash_evidence_is_preserved(tmp_path,monkeypatch):
    _configure(monkeypatch,tmp_path)
    store=FutuSyncEvidenceStore(tmp_path/'receipts')
    receipt=_receipt(observed_at_utc='2026-07-26T09:59:00Z')
    receipt['holdings_digest_version']='pm.futu_holdings_digest.v2'
    _publish_receipt(store,receipt)
    storage=SimpleNamespace(get_nav_on_date=lambda *args:None)
    service=PMQualityService(storage,receipt_store=store,
        artifact_store=QualityArtifactStore(tmp_path/'status.json'),instance_id='test',
        now_fn=lambda:datetime(2026,7,26,10,tzinfo=UTC))
    datasets={item['dataset_id']:item for item in service.refresh(accounts=['lx'])['datasets']}
    assert datasets['pm.cost_basis']['status']=='unavailable'
    assert datasets['pm.cost_basis']['reason_codes']==['EXACT_COST_PROOF_VERSION_REQUIRED']
    assert datasets['pm.cash_aggregate']['status']=='trusted'
    assert datasets['pm.fund_mmf']['status']=='trusted'


def test_cached_pre_upgrade_cost_trust_is_not_returned_as_new_proof(tmp_path):
    import json
    path=tmp_path/'status.json'
    payload=dict(producer=dict(service='portfolio-management',policy_version='quality-policy-v1'),
        datasets=[dict(dataset_id='pm.cost_basis',status='trusted',usable_for=['positions_display'],blocked_consumers=[],reason_codes=[]),
                  dict(dataset_id='pm.cash_aggregate',status='trusted',usable_for=['nav'])],
        summary=dict(dataset_counts=dict(trusted=2,unavailable=0,untrusted=0)))
    path.write_text(json.dumps(payload))
    before=path.read_bytes()
    readback=QualityArtifactStore(path).read()
    assert readback['datasets'][0]['status']=='unavailable'
    assert readback['datasets'][0]['usable_for']==[]
    assert readback['datasets'][1]['status']=='trusted'
    assert readback['summary']['dataset_counts']==dict(trusted=1,unavailable=1,untrusted=0)
    assert path.read_bytes()==before


def test_r2_complete_old_artifact_has_consistent_checks_blocks_and_incident(tmp_path,monkeypatch):
    from copy import deepcopy
    _configure(monkeypatch,tmp_path)
    receipt_store=FutuSyncEvidenceStore(tmp_path/'receipts')
    _publish_receipt(receipt_store,_receipt(observed_at_utc='2026-07-26T09:59:00Z'))
    artifact_store=QualityArtifactStore(tmp_path/'status.json')
    storage=SimpleNamespace(
        get_nav_history=lambda _account,days,fresh:[_final_nav()],
        audit_nav_history_duplicates=lambda account:dict(success=True,duplicate_group_count=0))
    service=PMQualityService(storage,receipt_store=receipt_store,
        artifact_store=artifact_store,now_fn=lambda:datetime(2026,7,26,10,tzinfo=UTC))
    original=service.build(accounts=['lx'])
    assert all(item['status']=='trusted' for item in original['datasets'])
    original['producer']['policy_version']='quality-policy-v1'
    other=deepcopy([item for item in original['datasets'] if item['dataset_id']!='pm.cost_basis'])
    artifact_store.publish(original)
    before=artifact_store.path.read_bytes()
    view=service.read_published()
    cost=next(item for item in view['datasets'] if item['dataset_id']=='pm.cost_basis')
    assert cost['status']=='unavailable'
    assert cost['required_evidence_complete'] is False
    assert cost['blocked_by']==['PM-COST-001']
    assert cost['blocked_consumers']==['cost_report','pnl_report']
    assert cost['usable_for']==[]
    assert all(check['status']=='fail' and check['severity']=='blocking' for check in cost['checks'])
    assert all('trusted' not in check['message'] for check in cost['checks'])
    assert {'cost_report','pnl_report'}<=set(view['summary']['blocking_consumers'])
    event=next(item for item in view['incidents'] if item['subject_id']=='pm.cost_basis')
    assert event['reason_code']=='EXACT_COST_PROOF_VERSION_REQUIRED'
    assert event['blocked_consumers']==cost['blocked_consumers']
    assert event==PMQualityService._incident(cost,view['observed_at_utc'])
    assert [item for item in view['datasets'] if item['dataset_id']!='pm.cost_basis']==other
    assert artifact_store.path.read_bytes()==before
    from src.service.application import PortfolioService
    from src.service.http import create_app
    from test_service_http import _client
    facade=PortfolioService.__new__(PortfolioService)
    facade._quality_service=service
    assert facade.quality_status()==view
    monkeypatch.setenv('PM_QUALITY_READ_TOKEN','synthetic-read-token')
    response=_client(create_app(service=facade)).get(
        '/quality/status',headers={'Authorization':'Bearer synthetic-read-token'})
    assert response.status_code==200,response.text
    assert response.json()==view
    assert artifact_store.path.read_bytes()==before
