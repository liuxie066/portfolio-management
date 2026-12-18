"""Offline PR-6 release-package recovery drill, template/CLI consistency, and doc checks."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
import time
import xml.etree.ElementTree as ET

import pytest

from scripts import (
    export_lynx_openapi,
    export_om_openapi,
    install_linux,
    install_macos,
    pm as pm_cli,
    serve as serve_cli,
)
from scripts.build_release_package import build as build_release_package
from src.app.cash_flow_effect_store import (
    CashFlowEffectStore,
    compute_effect_source_hash,
)
from src.app.compensation_service import CompensationService
from src.app.futu_sync_evidence import (
    FUTU_HOLDINGS_DIGEST_VERSION, FutuSyncEvidenceStore,
    futu_holdings_digest, futu_holdings_digest_legacy_v2,
)
from src.app.operation_state_store import OperationStateStore
from src.domain.cash_flow_contracts import CompletedCashFlowFacts
from src.models import AssetType, Holding, NAVHistory
from src.service.auth import BackupQuiesceCoordinator
from src.storage.sqlite import SqliteStorage, init_sqlite_storage

ROOT = Path(__file__).resolve().parents[1]
OM_OPENAPI_BASELINE_SHA256 = (
    "bc191d74793790e19cec3f2f1fec2056708d700779adbf0275a14c305aa1bcee"
)


@pytest.fixture(scope="module")
def extracted_release_runtime(tmp_path_factory) -> Path:
    """Build a real release runtime archive from current tree and extract it cleanly."""
    work = tmp_path_factory.mktemp("pr6-release-drill")
    repo = work / "repo"
    repo.mkdir()
    tracked = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
    ).decode().split("\0")
    for rel in set(tracked) - {""}:
        src_path = ROOT / rel
        if src_path.is_file():
            dst_path = repo / rel
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst_path)
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(repo)],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Drill Test",
            "-c",
            "user.email=drill@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "PR-6 drill fixture",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    archive, checksums = build_release_package(repo, work / "dist")
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    assert (
        checksums.read_text(encoding="utf-8")
        == f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n"
    )
    extract_root = work / "unpacked"
    extract_root.mkdir()
    with tarfile.open(archive) as tar:
        tar.extractall(extract_root, filter="data")
    runtime = extract_root / f"portfolio-management-{version}"
    assert runtime.is_dir()
    assert not (runtime / "tests").exists()
    assert not (runtime / "scripts" / "export_lynx_openapi.py").exists()
    assert (runtime / "scripts" / "migrate_feishu_to_sqlite.py").is_file()
    return runtime


def _seed_live_sqlite_runtime(data_dir: Path, mmf_dir: Path, *, legacy_v2=False) -> dict[str, str]:
    init_res = init_sqlite_storage(
        cutover_date="2026-01-01",
        data_dir=data_dir,
        confirm=True,
    )
    assert init_res["success"] is True

    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    storage.accounts.create_account(account_id="lx", display_name="LX Primary")
    storage.groups.create_group(
        group_id="core",
        name="Core Book",
        account_ids=["lx"],
    )
    storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="lx",
            broker="富途",
            quantity=12500.50,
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
            quantity=4000.00,
            currency="CNY",
        )
    )
    nav_day = date.today()
    storage.write_nav_record(
        NAVHistory(
            date=nav_day,
            account="lx",
            total_value=16500.50,
            shares=16500.50,
            nav=1.0,
            cash_value=16500.50,
            details={"finality": {"status": "final", "nav_date": nav_day.isoformat()}},
        ),
        dry_run=False,
    )

    cf_active = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 10),
            account="lx",
            broker="IBKR",
            amount=Decimal("2000.00"),
            currency="CNY",
            source="manual",
        )
    )
    cf_deleted = storage.add_cash_flow(
        CompletedCashFlowFacts.build(
            flow_date=date(2026, 2, 11),
            account="lx",
            broker="IBKR",
            amount=Decimal("500.00"),
            currency="CNY",
            source="manual",
        )
    )
    assert storage.delete_cash_flow_by_record_id(cf_deleted.record_id) is True

    effects = CashFlowEffectStore(data_dir / "cash_flow_effects.sqlite3")
    active_src = {
        "record_id": cf_active.record_id,
        "account": "lx",
        "broker": "IBKR",
        "currency": "CNY",
        "signed_amount": "2000.00",
        "flow_date": "2026-02-10",
    }
    effects.create_version(
        source=active_src,
        source_hash=compute_effect_source_hash(active_src),
        state="applied",
        mode="apply",
        effect_kind="cash_flow",
    )
    v1_src = {
        "record_id": cf_deleted.record_id,
        "account": "lx",
        "broker": "IBKR",
        "currency": "CNY",
        "signed_amount": "500.00",
        "flow_date": "2026-02-11",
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
        "flow_date": "2026-02-11",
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
    holding_src = {
        "record_id": "holding:CNY-CASH|lx|IBKR",
        "account": "lx",
        "broker": "IBKR",
        "currency": "CNY",
        "signed_amount": "0",
        "flow_date": "2026-02-12",
    }
    effects.create_version(
        source=holding_src,
        source_hash=compute_effect_source_hash(holding_src),
        state="record_only",
        mode="record_only",
        effect_kind="cash_holding_external_change",
    )
    futu_src = {
        "record_id": "futu-reconciliation:CNY-CASH|lx|富途",
        "account": "lx",
        "broker": "富途",
        "currency": "CNY",
        "signed_amount": "0",
        "flow_date": "2026-02-12",
    }
    effects.create_version(
        source=futu_src,
        source_hash=compute_effect_source_hash(futu_src),
        state="record_only",
        mode="record_only",
        effect_kind="broker_cash_reconciliation",
    )

    op_store = OperationStateStore(data_dir / "pm_operation_state.sqlite3")
    op_store.accept_futu_refresh(account="lx", request_id="cross-window-req-001")

    futu_store = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    # The fixture packages a temporary commit of the CURRENT working tree.
    # Exercise its current v3 receipt as well as explicit historical v2 recovery.
    digest_fn = futu_holdings_digest_legacy_v2 if legacy_v2 else futu_holdings_digest
    digest = digest_fn(storage.get_holdings_fresh(account="lx"))
    futu_store.save(
        "lx",
        "sync-drill-1",
        {"success": True, "account": "lx", "holdings_digest": digest,
         "holdings_digest_version": 'pm.futu_holdings_digest.v2' if legacy_v2 else FUTU_HOLDINGS_DIGEST_VERSION},
    )

    comp = CompensationService(
        storage=storage,
        queue_file=data_dir / "compensation_tasks.jsonl",
    )
    comp.record(
        operation_type="DRILL_MARKER",
        account="lx",
        payload={"targets": []},
        error="none",
    )

    quality_dir = data_dir / "quality"
    quality_dir.mkdir(parents=True, exist_ok=True)
    (quality_dir / "status.v1.json").write_text('{"stale": true}\n', encoding="utf-8")

    mmf_dir.mkdir(parents=True, exist_ok=True)
    mmf_file = mmf_dir / "lx.json"
    mmf_file.write_text(
        json.dumps({"account": "lx", "pending_cny": "0.00", "status": "verified"}) + "\n",
        encoding="utf-8",
    )
    return {"mmf_file": str(mmf_file), "request_id": "cross-window-req-001"}


def _start_quiesce_stub_server() -> tuple[ThreadingHTTPServer, str, list[str]]:
    coordinator = BackupQuiesceCoordinator()
    events: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/internal/backup-quiesce/status":
                events.append("status")
                self._send_json(200, coordinator.status())
                return
            self._send_json(404, {"success": False})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/internal/backup-quiesce/acquire":
                events.append("acquire")
                self._send_json(
                    200,
                    coordinator.acquire(
                        ttl_seconds=float(body.get("ttl_seconds", 60.0)),
                        reason=str(body.get("reason") or "drill"),
                    ),
                )
                return
            if self.path == "/internal/backup-quiesce/release":
                events.append("release")
                self._send_json(
                    200,
                    coordinator.release(lease_id=str(body.get("lease_id") or "")),
                )
                return
            self._send_json(404, {"success": False})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", events


def _write_runtime_pm_launcher(launcher: Path, runtime: Path, config_file: Path) -> None:
    launcher.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="{runtime}"
export PORTFOLIO_CONFIG_FILE="{config_file}"
exec "{sys.executable}" "{runtime / 'scripts' / 'pm.py'}" "$@"
""",
        encoding="utf-8",
    )
    launcher.chmod(0o755)


def _verify_and_restore_bundle_to_empty_dir(
    *,
    runtime: Path,
    launcher: Path,
    base_env: dict[str, str],
    bundle_dir: Path,
    restore_data: Path,
    seeded: dict[str, str],
) -> dict[str, object]:
    """Verify, restore into an empty dir, and read-validate one shipped-package bundle."""
    manifest_path = bundle_dir / "manifest.json"
    assert manifest_path.is_file(), f"missing manifest.json in {bundle_dir}"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    assert manifest["external_mmf_funding"]["configured"] is True
    assert "lx.json" in manifest["external_mmf_funding"]["files"]

    verify_proc = subprocess.run(
        [
            str(launcher),
            "storage",
            "restore",
            "--from",
            str(bundle_dir),
            "--target-data-dir",
            str(restore_data),
            "--expected-manifest-sha256",
            manifest_sha,
            "--verify-only",
            "--json",
        ],
        cwd=runtime,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify_proc.returncode == 0, verify_proc.stdout + verify_proc.stderr
    assert json.loads(verify_proc.stdout)["success"] is True
    assert not restore_data.exists()

    restore_started_utc = datetime.now(timezone.utc).isoformat()
    restore_started = time.monotonic()
    apply_proc = subprocess.run(
        [
            str(launcher),
            "storage",
            "restore",
            "--from",
            str(bundle_dir),
            "--target-data-dir",
            str(restore_data),
            "--expected-manifest-sha256",
            manifest_sha,
            "--apply",
            "--confirm",
            "--json",
        ],
        cwd=runtime,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    restore_elapsed = time.monotonic() - restore_started
    restore_finished_utc = datetime.now(timezone.utc).isoformat()
    assert apply_proc.returncode == 0, apply_proc.stdout + apply_proc.stderr
    assert json.loads(apply_proc.stdout)["success"] is True
    assert restore_elapsed > 0.0

    # Verify restored permissions, integrity, stale quality cleared, and cross-window inbox preserved
    assert not (restore_data / "quality" / "status.v1.json").exists()
    for db_name in ("portfolio.sqlite3", "cash_flow_effects.sqlite3", "pm_operation_state.sqlite3"):
        db_file = restore_data / db_name
        assert db_file.is_file()
        assert stat.S_IMODE(db_file.stat().st_mode) == 0o600
        conn = sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=ro", uri=True)
        try:
            assert [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()] == ["ok"]
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            conn.close()

    restored_op = OperationStateStore(restore_data / "pm_operation_state.sqlite3")
    restored_req = restored_op.get_futu_refresh(
        account="lx",
        request_id=seeded["request_id"],
    )
    assert restored_req is not None
    assert restored_req["request_id"] == seeded["request_id"]

    # Post-restore read commands succeed from the shipped runtime archive with zero Feishu creds
    restored_env = {**base_env, "PM_DATA_DIR": str(restore_data)}
    for cli_args in (
        ["config", "doctor", "--json"],
        ["accounts", "--no-service", "--json"],
        ["holdings", "--account", "lx", "--no-service", "--json"],
        ["nav", "--account", "lx", "--no-service", "--json"],
    ):
        proc = subprocess.run(
            [str(launcher), *cli_args],
            cwd=runtime,
            env=restored_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{cli_args} failed: {proc.stdout}\n{proc.stderr}"
        parsed = json.loads(proc.stdout)
        assert parsed.get("success") is True, parsed

    return {
        "bundle_dir": str(bundle_dir),
        "manifest_sha256": manifest_sha,
        "restore_dir": str(restore_data),
        "restore_started_utc": restore_started_utc,
        "restore_finished_utc": restore_finished_utc,
        "restore_elapsed_seconds": round(restore_elapsed, 6),
    }


@pytest.mark.parametrize('legacy_v2', [False, True], ids=['current_v3', 'historical_v2'])
def test_release_package_full_empty_dir_recovery_drill_with_mmf_and_cross_window_request(
    extracted_release_runtime: Path,
    tmp_path: Path,
    legacy_v2: bool,
):
    """Run end-to-end maintenance & online backup + tamper checks + independent empty-dir restores."""
    runtime = extracted_release_runtime
    source_data = tmp_path / "source-data"
    mmf_dir = tmp_path / "mmf-shared"
    backup_root = tmp_path / "backups"
    maint_restore_data = tmp_path / "restored-maintenance"
    online_restore_data = tmp_path / "restored-online"
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "account: lx\n"
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: true\n"
        "cash_flow:\n"
        "  effects:\n"
        "    cutover_date: '2026-01-01'\n",
        encoding="utf-8",
    )
    config_file.chmod(0o600)

    seeded = _seed_live_sqlite_runtime(source_data, mmf_dir, legacy_v2=legacy_v2)
    seeded_receipt = FutuSyncEvidenceStore(source_data / 'futu_sync_receipts').latest('lx')
    assert seeded_receipt['holdings_digest_version'] == (
        'pm.futu_holdings_digest.v2' if legacy_v2 else FUTU_HOLDINGS_DIGEST_VERSION)
    launcher = tmp_path / "pm-runtime"
    _write_runtime_pm_launcher(launcher, runtime, config_file)

    base_env = {
        **os.environ,
        "PYTHONPATH": str(runtime),
        "PORTFOLIO_CONFIG_FILE": str(config_file),
        "PORTFOLIO_PM_BIN": str(launcher),
        "PM_DATA_DIR": str(source_data),
        "PM_BACKUP_DIR": str(backup_root),
        "FUTU_MMF_FUNDING_DIR": str(mmf_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for key in list(base_env):
        if key.startswith(("FEISHU_", "PM_LYNX_")):
            base_env.pop(key)

    # 1. Maintenance-window backup via shipped portfolio_scheduled_job.sh
    maint_started_utc = datetime.now(timezone.utc).isoformat()
    maint_started = time.monotonic()
    maint_proc = subprocess.run(
        [str(runtime / "scripts" / "portfolio_scheduled_job.sh"), "sqlite-backup"],
        cwd=runtime,
        env={**base_env, "PM_BACKUP_QUIESCE_MODE": "maintenance", "PM_BACKUP_TIMEOUT": "30"},
        capture_output=True,
        text=True,
        check=False,
    )
    maint_elapsed = time.monotonic() - maint_started
    maint_finished_utc = datetime.now(timezone.utc).isoformat()
    assert maint_proc.returncode == 0, maint_proc.stdout + maint_proc.stderr
    maint_payload = json.loads(maint_proc.stdout)
    assert maint_payload["success"] is True
    assert maint_payload["mode"] == "consistent-recovery"
    assert maint_elapsed > 0.0
    maint_bundle_dir = Path(maint_payload["out_dir"])
    assert maint_bundle_dir.is_dir()

    # 2. Online-quiesce backup via shipped portfolio_scheduled_job.sh + loopback quiesce server
    server, service_url, quiesce_events = _start_quiesce_stub_server()
    try:
        online_started_utc = datetime.now(timezone.utc).isoformat()
        online_started = time.monotonic()
        online_proc = subprocess.run(
            [str(runtime / "scripts" / "portfolio_scheduled_job.sh"), "sqlite-backup"],
            cwd=runtime,
            env={
                **base_env,
                "PORTFOLIO_SERVICE_URL": service_url,
                "PM_BACKUP_QUIESCE_MODE": "online",
                "PM_BACKUP_TIMEOUT": "30",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        online_elapsed = time.monotonic() - online_started
        online_finished_utc = datetime.now(timezone.utc).isoformat()
    finally:
        server.shutdown()
        server.server_close()

    assert online_proc.returncode == 0, online_proc.stdout + online_proc.stderr
    online_payload = json.loads(online_proc.stdout)
    assert online_payload["success"] is True
    assert online_payload["mode"] == "consistent-recovery"
    assert online_elapsed > 0.0
    assert quiesce_events[0] == "acquire"
    assert quiesce_events[-1] == "release"
    assert "status" in quiesce_events

    online_bundle_dir = Path(online_payload["out_dir"])
    assert online_bundle_dir.is_dir()
    assert maint_bundle_dir != online_bundle_dir

    online_manifest_path = online_bundle_dir / "manifest.json"
    online_manifest_sha = hashlib.sha256(online_manifest_path.read_bytes()).hexdigest()

    # 3. Wrong expected_manifest_sha256 fails closed on both maintenance and online bundles
    for bundle_dir, restore_target in (
        (maint_bundle_dir, maint_restore_data),
        (online_bundle_dir, online_restore_data),
    ):
        bad_hash_proc = subprocess.run(
            [
                str(launcher),
                "storage",
                "restore",
                "--from",
                str(bundle_dir),
                "--target-data-dir",
                str(restore_target),
                "--expected-manifest-sha256",
                "0" * 64,
                "--verify-only",
                "--json",
            ],
            cwd=runtime,
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert json.loads(bad_hash_proc.stdout)["success"] is False

    # 4. External MMF tamper fails closed before restore
    mmf_path = Path(seeded["mmf_file"])
    original_mmf_bytes = mmf_path.read_bytes()
    mmf_path.write_text('{"account": "lx", "pending_cny": "9999.00"}\n', encoding="utf-8")
    tamper_proc = subprocess.run(
        [
            str(launcher),
            "storage",
            "restore",
            "--from",
            str(online_bundle_dir),
            "--target-data-dir",
            str(online_restore_data),
            "--expected-manifest-sha256",
            online_manifest_sha,
            "--verify-only",
            "--json",
        ],
        cwd=runtime,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert json.loads(tamper_proc.stdout)["success"] is False
    mmf_path.write_bytes(original_mmf_bytes)

    # 5. Non-empty target directory fails closed
    non_empty_dir = tmp_path / "non-empty"
    non_empty_dir.mkdir()
    (non_empty_dir / "existing.txt").write_text("occupied\n", encoding="utf-8")
    non_empty_proc = subprocess.run(
        [
            str(launcher),
            "storage",
            "restore",
            "--from",
            str(online_bundle_dir),
            "--target-data-dir",
            str(non_empty_dir),
            "--expected-manifest-sha256",
            online_manifest_sha,
            "--apply",
            "--confirm",
            "--json",
        ],
        cwd=runtime,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert json.loads(non_empty_proc.stdout)["success"] is False

    # 6. Independently restore & read-validate BOTH maintenance and online bundles into separate empty dirs
    maint_restore_evidence = _verify_and_restore_bundle_to_empty_dir(
        runtime=runtime,
        launcher=launcher,
        base_env=base_env,
        bundle_dir=maint_bundle_dir,
        restore_data=maint_restore_data,
        seeded=seeded,
    )
    online_restore_evidence = _verify_and_restore_bundle_to_empty_dir(
        runtime=runtime,
        launcher=launcher,
        base_env=base_env,
        bundle_dir=online_bundle_dir,
        restore_data=online_restore_data,
        seeded=seeded,
    )

    # 7. Persist and assert structured local drill timing evidence (distinct from production cutover SLA)
    timing_evidence = {
        "scope": "local_fixture_drill",
        "scope_note": "Local fixture timing only; does not constitute a production cutover SLA.",
        "maintenance": {
            "backup_started_utc": maint_started_utc,
            "backup_finished_utc": maint_finished_utc,
            "backup_elapsed_seconds": round(maint_elapsed, 6),
            **maint_restore_evidence,
            "total_drill_elapsed_seconds": round(
                maint_elapsed + float(maint_restore_evidence["restore_elapsed_seconds"]),
                6,
            ),
        },
        "online": {
            "backup_started_utc": online_started_utc,
            "backup_finished_utc": online_finished_utc,
            "backup_elapsed_seconds": round(online_elapsed, 6),
            **online_restore_evidence,
            "total_drill_elapsed_seconds": round(
                online_elapsed + float(online_restore_evidence["restore_elapsed_seconds"]),
                6,
            ),
        },
    }
    timing_path = tmp_path / "recovery_drill_timing_evidence.json"
    timing_path.write_text(json.dumps(timing_evidence, indent=2) + "\n", encoding="utf-8")
    loaded_timing = json.loads(timing_path.read_text(encoding="utf-8"))
    for mode_key in ("maintenance", "online"):
        entry = loaded_timing[mode_key]
        assert entry["backup_started_utc"] <= entry["backup_finished_utc"]
        assert entry["restore_started_utc"] <= entry["restore_finished_utc"]
        assert entry["backup_elapsed_seconds"] > 0.0
        assert entry["restore_elapsed_seconds"] > 0.0
        assert entry["total_drill_elapsed_seconds"] > 0.0
    assert loaded_timing["maintenance"]["bundle_dir"] != loaded_timing["online"]["bundle_dir"]
    assert loaded_timing["maintenance"]["restore_dir"] != loaded_timing["online"]["restore_dir"]
    print(f"RECOVERY_DRILL_TIMING={json.dumps(loaded_timing, sort_keys=True)}")


def test_release_package_cli_with_explicit_deployment_env_in_clean_shell(
    extracted_release_runtime: Path,
    tmp_path: Path,
):
    """Verify documented PORTFOLIO_CONFIG_FILE/PM_DATA_DIR/PM_REPORTS_DIR bindings work in an empty env."""
    runtime = extracted_release_runtime
    ext_cfg = tmp_path / "external" / "config.yaml"
    ext_data = tmp_path / "external" / ".data"
    ext_reports = tmp_path / "external" / "reports"
    ext_cfg.parent.mkdir(parents=True)
    ext_reports.mkdir(parents=True)
    ext_cfg.write_text(
        "account: lx\n"
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "cash_flow:\n"
        "  effects:\n"
        "    cutover_date: '2026-01-01'\n",
        encoding="utf-8",
    )
    ext_cfg.chmod(0o600)

    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PORTFOLIO_CONFIG_FILE": str(ext_cfg),
        "PM_DATA_DIR": str(ext_data),
        "PM_REPORTS_DIR": str(ext_reports),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    init_proc = subprocess.run(
        [sys.executable, str(runtime / "scripts" / "pm.py"), "storage", "init", "--backend", "sqlite", "--cutover-date", "2026-01-01", "--confirm", "--json"],
        cwd=runtime,
        env={**clean_env, "PYTHONPATH": str(runtime)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert init_proc.returncode == 0, init_proc.stdout + init_proc.stderr
    assert json.loads(init_proc.stdout)["success"] is True
    assert (ext_data / "portfolio.sqlite3").is_file()
    assert not (runtime / ".data" / "portfolio.sqlite3").exists()

    doctor_proc = subprocess.run(
        [sys.executable, str(runtime / "scripts" / "pm.py"), "config", "doctor", "--json"],
        cwd=runtime,
        env={**clean_env, "PYTHONPATH": str(runtime)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert doctor_proc.returncode == 0, doctor_proc.stdout + doctor_proc.stderr
    doctor_payload = json.loads(doctor_proc.stdout)
    assert doctor_payload["success"] is True
    assert doctor_payload["storage_backend"] == "sqlite"
    assert Path(doctor_payload["config_file"]).resolve() == ext_cfg.resolve()
    assert Path(doctor_payload["sqlite_db_path"]).resolve() == (ext_data / "portfolio.sqlite3").resolve()


def _strip_exec_wrappers(tokens: list[str]) -> list[str]:
    idx = 0
    if idx < len(tokens) and tokens[idx] == "/usr/bin/env":
        idx += 1
        while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
            idx += 1
    if idx < len(tokens) and tokens[idx] == "/usr/bin/flock":
        idx += 3  # /usr/bin/flock -n <lockfile>
    if idx < len(tokens) and tokens[idx] == "/usr/bin/lockf":
        idx += 5  # /usr/bin/lockf -k -t 0 <lockfile>
    return tokens[idx:]


def test_systemd_and_launchd_templates_match_real_cli_parsers_and_have_no_secrets(
    tmp_path: Path,
    monkeypatch,
):
    """Every pm/serve.py/scheduled-job command in Linux & macOS templates must parse against real parsers."""
    pm_parser = pm_cli.build_parser()
    serve_parser = serve_cli.build_parser()

    # Linux templates
    linux_args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
    ])
    paths = install_linux.build_paths(linux_args)
    linux_units = [
        install_linux.render_service_unit(paths, run_user="portfolio", mode="morning"),
        install_linux.render_service_unit(paths, run_user="portfolio", mode="evening"),
        install_linux.render_cash_flow_service_unit(paths, run_user="portfolio"),
        install_linux.render_api_service_unit(paths, run_user="portfolio", enable_lynx_api=True),
        install_linux.render_quality_service_unit(paths, run_user="portfolio"),
        install_linux.render_receipt_service_unit(paths, run_user="portfolio"),
        install_linux.render_sqlite_backup_service_unit(paths, run_user="portfolio"),
        install_linux.render_holdings_event_service_unit(paths, run_user="portfolio"),
        install_linux.render_feishu_preflight_service_unit(paths, run_user="portfolio"),
        install_linux.render_feishu_preflight_service_unit(
            paths,
            run_user="portfolio",
            storage_backend="sqlite",
            feishu_notifications_enabled=False,
            enable_lynx_api=True,
        ),
    ]

    for unit_text in linux_units:
        for forbidden in ("app_secret=", "PM_LYNX_API_TOKEN=", "FEISHU_AGENT_APP_SECRET="):
            assert forbidden not in unit_text
        for line in unit_text.splitlines():
            if not line.startswith("ExecStart="):
                continue
            tokens = _strip_exec_wrappers(shlex.split(line.split("=", 1)[1]))
            assert tokens
            if tokens[0] == str(paths.launcher_path):
                pm_parser.parse_args(tokens[1:])
            elif len(tokens) >= 2 and tokens[1].endswith("scripts/serve.py"):
                serve_parser.parse_args(tokens[2:])
            elif tokens[0].endswith("scripts/portfolio_scheduled_job.sh"):
                assert tokens[1] in {"morning", "evening", "morning-resume", "sqlite-backup"}
            else:
                pytest.fail(f"unexpected Linux ExecStart command: {tokens}")

    # macOS LaunchAgent plist XML + real parser checks
    monkeypatch.setattr(install_macos.sys, "platform", "darwin")
    monkeypatch.setattr(install_macos, "PLUTIL", "/usr/bin/true")
    mac_app = tmp_path / "mac-app"
    (mac_app / ".venv/bin").mkdir(parents=True)
    (mac_app / "scripts").mkdir()
    for rel in (
        "pm",
        "scripts/pm.py",
        "scripts/serve.py",
        "scripts/portfolio_scheduled_job.sh",
        "scripts/macos_preflight.sh",
        ".venv/bin/python",
        ".venv/pyvenv.cfg",
    ):
        f = mac_app / rel
        f.write_text("placeholder\n", encoding="utf-8")
        f.chmod(0o700)
    mac_cfg = tmp_path / "mac-config.yaml"
    mac_cfg.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")
    mac_cfg.chmod(0o600)
    keychain = tmp_path / "login.keychain-db"
    keychain.write_bytes(b"fixture")
    keychain.chmod(0o600)
    for d in ("mac-data", "mac-reports", "mac-logs", "mac-agents"):
        p = tmp_path / d
        p.mkdir()
        p.chmod(0o700)

    mac_args = install_macos.build_parser().parse_args([
        "--plan",
        "--app-dir", str(mac_app),
        "--config-file", str(mac_cfg),
        "--data-dir", str(tmp_path / "mac-data"),
        "--reports-dir", str(tmp_path / "mac-reports"),
        "--log-dir", str(tmp_path / "mac-logs"),
        "--launch-agents-dir", str(tmp_path / "mac-agents"),
        "--keychain-file", str(keychain),
    ])
    _, rendered_plists = install_macos.build_plan(mac_args)
    for suffix, blob in rendered_plists.items():
        # Strict XML well-formedness + plist round-trip
        ET.fromstring(blob)
        job = plistlib.loads(blob)
        tokens = _strip_exec_wrappers(list(job["ProgramArguments"]))
        if tokens[0] == str(mac_app / "pm"):
            pm_parser.parse_args(tokens[1:])
        elif len(tokens) >= 2 and tokens[1].endswith("scripts/serve.py"):
            serve_parser.parse_args(tokens[2:])
        elif tokens[0].endswith("scripts/portfolio_scheduled_job.sh"):
            assert tokens[1] in {"morning", "evening", "morning-resume", "sqlite-backup"}
        elif tokens[:1] == ["/bin/bash"] and tokens[1].endswith("scripts/macos_preflight.sh"):
            pass
        else:
            pytest.fail(f"unexpected macOS ProgramArguments for {suffix}: {tokens}")


def test_pr6_docs_and_openapi_contracts_stay_aligned():
    """Verify OM & Lynx OpenAPI contracts have zero drift and docs enforce v7 T0/T1 & backup rules."""
    om_contract = ROOT / "contracts" / "om-api" / "v1.openapi.json"
    lynx_contract = ROOT / "contracts" / "lynx-api" / "v1.openapi.json"

    assert hashlib.sha256(om_contract.read_bytes()).hexdigest() == OM_OPENAPI_BASELINE_SHA256
    assert om_contract.read_text(encoding="utf-8") == export_om_openapi.render_contract()
    assert lynx_contract.read_text(encoding="utf-8") == export_lynx_openapi.render_contract()

    migrations_doc = (ROOT / "docs" / "migrations.md").read_text(encoding="utf-8")
    runbook_doc = (ROOT / "docs" / "runbook.md").read_text(encoding="utf-8")
    deploy_linux_doc = (ROOT / "docs" / "deploy-linux.md").read_text(encoding="utf-8")
    deploy_mac_doc = (ROOT / "docs" / "deploy-macos-operations.md").read_text(encoding="utf-8")
    service_doc = (ROOT / "docs" / "service.md").read_text(encoding="utf-8")
    schema_doc = (ROOT / "docs" / "schema.md").read_text(encoding="utf-8")

    assert "no automatic write-back\n  sync to Feishu" in migrations_doc
    assert "pm storage cutover-baseline" in migrations_doc
    assert "pm storage verify-t0" in migrations_doc
    assert "pm storage diff-baseline" in migrations_doc
    assert "pm cash-flow effects resolve-legacy-applying" in migrations_doc
    assert "pm cash-flow effects recover" in runbook_doc
    assert "no automatic write-back to Feishu" in runbook_doc
    assert "portfolio-sqlite-backup.timer" in deploy_linux_doc
    assert "pm-lynx-api-token" in deploy_linux_doc
    assert "export_lynx_openapi --check" in deploy_linux_doc
    assert "com.liuxie.portfolio-management.sqlite-backup" in deploy_mac_doc
    assert "pm-lynx-api-token" in deploy_mac_doc
    assert "/api/lynx/v1/*" in service_doc
    assert "/internal/backup-quiesce/*" in service_doc
    assert "SQLite Primary Storage Schema (v1)" in schema_doc
    assert "effect_apply_receipts" in schema_doc
    assert "PORTFOLIO_CONFIG_FILE" in deploy_mac_doc
    assert "PM_DATA_DIR" in deploy_mac_doc
    assert "PORTFOLIO_CONFIG_FILE" in migrations_doc
    assert "--data-dir \"${PM_DATA_DIR}\"" in migrations_doc
    assert "PORTFOLIO_CONFIG_FILE" in runbook_doc
    assert "service.backup_quiesce.enabled: true" in migrations_doc
    assert "PM_BACKUP_ONLINE_QUIESCE_ENABLED=true" in migrations_doc
    assert "ONLINE_QUIESCE_NOT_ENABLED" in migrations_doc
    assert "manifest.json" in migrations_doc
    quality_workflow = (ROOT / ".github" / "workflows" / "quality-contract.yml").read_text(encoding="utf-8")
    assert "httpx" in quality_workflow


def test_migrations_doc_shadow_and_staging_paths_pass_real_isolation_validator(
    tmp_path: Path,
    monkeypatch,
):
    """Documented Phase 1/2/3 shadow & staging paths must stay outside PM_DATA_DIR and never collide."""
    import re

    from src import config as app_config
    from src.maintenance.sqlite_migration import (
        MigrationError,
        _validate_isolated_shadow_output_path,
    )

    migrations_doc = (ROOT / "docs" / "migrations.md").read_text(encoding="utf-8")
    assert "${PM_DATA_DIR}/migration/shadow-effects" not in migrations_doc

    normalized_doc = migrations_doc.replace("\\\n", " ")
    shadow_outs = re.findall(r'--shadow-effects-out\s+"([^"]+)"', normalized_doc)
    shadow_dbs = re.findall(r'--shadow-effects-db\s+"([^"]+)"', normalized_doc)
    staging_targets = re.findall(r'import-feishu\s+[^\n]*--target\s+"([^"]+)"', normalized_doc)

    assert len(shadow_outs) == 2, f"expected initial and final --shadow-effects-out, got {shadow_outs}"
    assert shadow_outs[0] != shadow_outs[1], "Phase 2 and Phase 3 shadow outputs must use distinct files"
    assert shadow_dbs == [shadow_outs[1]], "cutover-baseline must reference the final post-freeze shadow DB"
    assert len(set(staging_targets)) == 2, f"expected distinct initial and final staging DBs, got {staging_targets}"

    live_data = tmp_path / "live-data"
    migration_dir = tmp_path / "isolated-migration"
    live_data.mkdir()
    migration_dir.mkdir()
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"data:\n  dir: {live_data}\nstorage:\n  backend: sqlite\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(app_config, "_cached_config", None)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("PM_DATA_DIR", str(live_data))
    app_config.reload_config()

    def _expand(template: str) -> Path:
        return Path(
            template.replace("${PM_DATA_DIR}", str(live_data)).replace(
                "${PM_MIGRATION_DIR}", str(migration_dir)
            )
        )

    for raw_shadow, raw_staging in zip(shadow_outs, dict.fromkeys(staging_targets)):
        expanded_shadow = _expand(raw_shadow)
        expanded_staging = _expand(raw_staging)
        validated = _validate_isolated_shadow_output_path(
            expanded_shadow,
            resolved_effects=live_data / "cash_flow_effects.sqlite3",
            resolved_op=live_data / "pm_operation_state.sqlite3",
            resolved_sqlite=expanded_staging,
            resolved_data=live_data,
        )
        assert validated == expanded_shadow.resolve()
        assert not validated.is_relative_to(live_data.resolve())

    # Confirm the real validator still rejects any path inside live PM_DATA_DIR.
    with pytest.raises(MigrationError) as conflict_exc:
        _validate_isolated_shadow_output_path(
            live_data / "migration" / "shadow-effects.sqlite3",
            resolved_effects=live_data / "cash_flow_effects.sqlite3",
            resolved_op=live_data / "pm_operation_state.sqlite3",
            resolved_sqlite=_expand(shadow_outs[0]).with_name("staging.sqlite3"),
            resolved_data=live_data,
        )
    assert conflict_exc.value.code == "SHADOW_OUTPUT_PATH_CONFLICT"
    app_config._cached_config = None


def test_online_backup_default_disabled_fails_closed_and_enabled_produces_manifest(
    tmp_path: Path,
    monkeypatch,
):
    """Prove online backup rejects default backup_quiesce.enabled=false and succeeds when enabled."""
    from src import config as app_config
    from src.storage.sqlite.backup import BackupQuiesceError, backup_consistent_recovery

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"account: lx\ndata:\n  dir: {data_dir}\nstorage:\n  backend: sqlite\n"
        "service:\n  backup_quiesce:\n    enabled: false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(app_config, "_cached_config", None)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    monkeypatch.delenv("PM_BACKUP_ONLINE_QUIESCE_ENABLED", raising=False)
    app_config.reload_config()

    with pytest.raises(BackupQuiesceError) as exc:
        backup_consistent_recovery(
            out_dir=tmp_path / "backup-disabled",
            data_dir=data_dir,
            quiesce_mode="online",
            timeout=5.0,
        )
    assert exc.value.code == "ONLINE_QUIESCE_NOT_ENABLED"
    assert not (tmp_path / "backup-disabled").exists()

    # Enabling via PM_BACKUP_ONLINE_QUIESCE_ENABLED=true + live loopback quiesce produces a manifest.
    server, url, events = _start_quiesce_stub_server()
    try:
        cfg_path.write_text(
            f"account: lx\ndata:\n  dir: {data_dir}\nstorage:\n  backend: sqlite\n"
            f"service:\n  url: {url}\n  backup_quiesce:\n    enabled: false\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("PM_BACKUP_ONLINE_QUIESCE_ENABLED", "true")
        app_config.reload_config()
        out_dir = tmp_path / "backup-enabled"
        res = backup_consistent_recovery(
            out_dir=out_dir,
            data_dir=data_dir,
            quiesce_mode="online",
            timeout=5.0,
        )
        assert res["success"] is True
        assert (out_dir / "manifest.json").is_file()
        assert "acquire" in events and "release" in events
    finally:
        server.shutdown()
        server.server_close()
        app_config._cached_config = None


def test_migrations_doc_parity_cutover_dates_nested_yaml_and_secure_linux_agent_delivery(
    tmp_path: Path,
    monkeypatch,
):
    """Verify docs/migrations.md parity-check dates, cutover rehearsal date, nested YAML, and Linux Agent credential delivery."""
    import re
    import shlex

    import yaml

    from scripts import install_linux, install_macos, pm as pm_cli
    from src import config as app_config
    from src.feishu_client import FeishuClient
    from src.maintenance.sqlite_migration import (
        MigrationError,
        _validate_iso_date_arg,
        verify_l2_parity,
    )

    migrations_doc = (ROOT / "docs" / "migrations.md").read_text(encoding="utf-8")
    normalized_doc = migrations_doc.replace("\\\n", " ")

    # 1. Both parity-check commands include --existing-nav-date and --nav-date and parse cleanly via real CLI parser.
    parity_lines = [
        line.strip()
        for line in normalized_doc.splitlines()
        if "storage parity-check" in line
    ]
    assert len(parity_lines) == 2, f"expected 2 parity-check commands, got {parity_lines}"
    parser = pm_cli.build_parser()

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    staged = tmp_path / "staged.sqlite3"
    shutil.copy2(data_dir / "portfolio.sqlite3", staged)

    for line in parity_lines:
        cmd_tail = line[line.index("storage parity-check"):]
        rendered = (
            cmd_tail
            .replace("${PM_MIGRATION_DIR}", str(tmp_path))
            .replace("<EXISTING_YYYY-MM-DD>", "2026-01-05")
            .replace("<CALCULABLE_YYYY-MM-DD>", "2026-01-06")
            .replace("YYYY-MM", "2026-01")
        )
        parsed = parser.parse_args(shlex.split(rendered))
        assert parsed.existing_nav_date == "2026-01-05"
        assert parsed.nav_date == "2026-01-06"
        assert _validate_iso_date_arg(parsed.existing_nav_date, label="existing_nav_date") == "2026-01-05"
        assert _validate_iso_date_arg(parsed.nav_date, label="calculable_nav_date") == "2026-01-06"

    # Confirm omitting dates still fails closed with MISSING_NAV_SCENARIO_DATES.
    with pytest.raises(MigrationError) as missing_exc:
        verify_l2_parity(
            feishu_storage=object(),
            sqlite_path=staged,
            accounts=["lx"],
            as_of_month="2026-01",
            data_dir=data_dir,
            existing_nav_date=None,
            calculable_nav_date=None,
        )
    assert missing_exc.value.code == "MISSING_NAV_SCENARIO_DATES"

    # 2. cutover-baseline command includes --rehearsal-nav-date and parses cleanly via real CLI parser.
    cutover_lines = [
        line.strip()
        for line in normalized_doc.splitlines()
        if "storage cutover-baseline" in line
    ]
    assert len(cutover_lines) == 1
    cutover_tail = cutover_lines[0][cutover_lines[0].index("storage cutover-baseline"):]
    cutover_rendered = (
        cutover_tail
        .replace("${PM_DATA_DIR}", str(data_dir))
        .replace("${PM_MIGRATION_DIR}", str(tmp_path))
        .replace("<CALCULABLE_YYYY-MM-DD>", "2026-01-06")
    )
    cutover_parsed = parser.parse_args(shlex.split(cutover_rendered))
    assert cutover_parsed.rehearsal_nav_date == "2026-01-06"
    assert cutover_parsed.quiesce_mode == "maintenance"

    # 3. Documented nested YAML snippet is valid and read identically by runtime and both installers.
    yaml_blocks = re.findall(r"```yaml\n(.*?)```", migrations_doc, flags=re.DOTALL)
    assert yaml_blocks, "expected copy-pasteable nested YAML block in docs/migrations.md"
    snippet_cfg = tmp_path / "snippet-config.yaml"
    snippet_cfg.write_text(yaml_blocks[0], encoding="utf-8")
    snippet_payload = yaml.safe_load(yaml_blocks[0])
    assert isinstance(snippet_payload, dict)

    linux_profile = install_linux._read_config_deployment_profile(snippet_cfg)
    mac_profile = install_macos._deployment_profile(snippet_payload)
    monkeypatch.setattr(app_config, "_cached_config", None)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(snippet_cfg))
    for env_k in (
        "PM_STORAGE_BACKEND",
        "PM_FEISHU_NOTIFICATIONS_ENABLED",
        "PM_BACKUP_ONLINE_QUIESCE_ENABLED",
    ):
        monkeypatch.delenv(env_k, raising=False)
    app_config.reload_config()
    assert linux_profile["storage_backend"] == mac_profile["storage_backend"] == app_config.get_storage_backend() == "sqlite"
    assert linux_profile["backup_quiesce_enabled"] is app_config.get_backup_online_quiesce_enabled() is True
    assert linux_profile["feishu_notifications_enabled"] is mac_profile["feishu_notifications_enabled"] is True

    # 4. Linux migration helper uses least-privilege systemd-run Agent credential (never Listener or plaintext).
    assert "linux_agent_pm()" in migrations_doc
    assert "systemd-run --wait --pipe --collect" in migrations_doc
    assert "LoadCredentialEncrypted=pm-feishu-agent-app-secret" in migrations_doc
    assert "PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1" in migrations_doc
    assert 'CREDENTIALS_DIRECTORY="/run/credentials/${unit_name}.service"' in migrations_doc
    assert "LoadCredentialEncrypted=pm-feishu-listener-app-secret" not in migrations_doc
    assert "FEISHU_AGENT_APP_SECRET=" not in migrations_doc

    # Verify real FeishuClient fails closed in plain shell without CREDENTIALS_DIRECTORY,
    # and resolves cleanly when CREDENTIALS_DIRECTORY provides pm-feishu-agent-app-secret.
    feishu_cfg = tmp_path / "feishu-agent-only.yaml"
    feishu_cfg.write_text(
        "storage:\n  backend: feishu\n"
        "feishu:\n  agent:\n    app_id: cli_agent_fixture\n    open_id: ou_operator_fixture\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(app_config, "_cached_config", None)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(feishu_cfg))
    for env_k in (
        "CREDENTIALS_DIRECTORY",
        "FEISHU_APP_SECRET",
        "FEISHU_AGENT_APP_SECRET",
        "PM_CREDENTIAL_BACKEND",
    ):
        monkeypatch.delenv(env_k, raising=False)
    monkeypatch.setenv("PM_REQUIRE_SECURE_FEISHU_CREDENTIALS", "1")
    app_config.reload_config()

    with pytest.raises(ValueError):
        FeishuClient()

    cred_dir = tmp_path / "run-credentials"
    cred_dir.mkdir(mode=0o700)
    secret_file = cred_dir / "pm-feishu-agent-app-secret"
    secret_file.write_text("ephemeral-agent-secret-fixture\n", encoding="utf-8")
    secret_file.chmod(0o400)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    app_config.reload_config()

    client = FeishuClient()
    assert client.app_id == "cli_agent_fixture"
    assert client.app_secret == "ephemeral-agent-secret-fixture"
    app_config._cached_config = None


def test_migrations_doc_t0_verify_t1_diff_and_recovery_doctor_identity_and_credentials(
    tmp_path: Path,
    monkeypatch,
):
    """Verify docs/migrations.md keeps 0700 migration dir, runs local checks as PM_RUN_USER, and injects Agent cred for doctor when notifications stay enabled."""
    import shlex

    from scripts import pm as pm_cli
    from src import config as app_config

    migrations_doc = (ROOT / "docs" / "migrations.md").read_text(encoding="utf-8")
    normalized_doc = migrations_doc.replace("\\\n", " ")

    # 1. Migration dir stays 0700 owned by PM_RUN_USER; both linux_agent_pm and linux_service_pm run as PM_RUN_USER.
    assert 'sudo install -d -o "${PM_RUN_USER}" -m 0700 "${PM_MIGRATION_DIR}"' in migrations_doc
    assert "linux_service_pm()" in migrations_doc
    service_fn_start = migrations_doc.index("linux_service_pm()")
    service_fn_end = migrations_doc.index("\n}", service_fn_start)
    service_fn_body = migrations_doc[service_fn_start : service_fn_end + 2]
    assert '--property=User="${PM_RUN_USER}"' in service_fn_body
    assert '--property=WorkingDirectory="${PM_APP_DIR}"' in service_fn_body
    assert 'PORTFOLIO_CONFIG_FILE="${PORTFOLIO_CONFIG_FILE}"' in service_fn_body
    assert 'PM_DATA_DIR="${PM_DATA_DIR}"' in service_fn_body
    assert 'PM_MIGRATION_DIR="${PM_MIGRATION_DIR}"' in service_fn_body
    assert "LoadCredentialEncrypted" not in service_fn_body

    # 2. verify-t0, diff-baseline, and restore run through linux_service_pm (never bare ./pm from a different login user).
    assert "./pm storage verify-t0" not in normalized_doc
    assert "./pm storage diff-baseline" not in normalized_doc
    assert "./pm storage restore" not in normalized_doc
    assert "./pm config doctor" not in normalized_doc
    assert "./pm quality refresh" not in normalized_doc
    assert "linux_service_pm storage verify-t0" in normalized_doc
    assert "linux_service_pm storage diff-baseline" in normalized_doc
    assert "linux_service_pm storage restore" in normalized_doc
    assert "linux_agent_pm config doctor --require-secure-feishu --json" in normalized_doc
    assert "linux_service_pm config doctor --json" in normalized_doc
    assert "linux_agent_pm quality refresh --json" in normalized_doc
    assert "linux_service_pm quality refresh --json" in normalized_doc

    # Parse extracted verify-t0, diff-baseline, and config doctor commands via real CLI parser.
    parser = pm_cli.build_parser()
    for prefix in (
        "linux_service_pm storage verify-t0",
        "linux_service_pm storage diff-baseline",
    ):
        matches = [line.strip() for line in normalized_doc.splitlines() if prefix in line]
        assert matches, f"missing command {prefix}"
        tail = matches[0][matches[0].index("storage "):].replace("${PM_MIGRATION_DIR}", str(tmp_path))
        parsed = parser.parse_args(shlex.split(tail))
        assert parsed.baseline.endswith("cutover_baseline.json")

    parsed_secure_doctor = parser.parse_args(shlex.split("config doctor --require-secure-feishu --json"))
    assert parsed_secure_doctor.require_secure_feishu is True
    parsed_local_doctor = parser.parse_args(shlex.split("config doctor --json"))
    assert parsed_local_doctor.require_secure_feishu is False

    # 3. Runtime config doctor parity for both notification states after T1 SQLite restore.
    data_dir = tmp_path / "restored-data"
    data_dir.mkdir(mode=0o750)
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)

    notif_on_cfg = tmp_path / "sqlite-notif-on.yaml"
    notif_on_cfg.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: true\n"
        "feishu:\n"
        "  agent:\n"
        "    app_id: cli_agent_fixture\n"
        "    open_id: ou_operator_fixture\n",
        encoding="utf-8",
    )
    notif_off_cfg = tmp_path / "sqlite-notif-off.yaml"
    notif_off_cfg.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )

    for env_k in (
        "CREDENTIALS_DIRECTORY",
        "FEISHU_APP_SECRET",
        "FEISHU_AGENT_APP_SECRET",
        "PM_CREDENTIAL_BACKEND",
        "PM_STORAGE_BACKEND",
        "PM_FEISHU_NOTIFICATIONS_ENABLED",
        "PM_SQLITE_DB_PATH",
    ):
        monkeypatch.delenv(env_k, raising=False)
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PM_REQUIRE_SECURE_FEISHU_CREDENTIALS", "1")

    # Notifications ON in bare shell (missing CREDENTIALS_DIRECTORY) fails closed on missing Agent secret.
    monkeypatch.setattr(app_config, "_cached_config", None)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(notif_on_cfg))
    app_config.reload_config()
    bare_report = app_config.validate_deploy_config(require_secure_feishu=True)
    assert bare_report["success"] is False
    assert any(issue.get("key") == "feishu.agent.app_secret" for issue in bare_report["issues"])

    # Notifications ON with systemd CREDENTIALS_DIRECTORY (linux_agent_pm) succeeds.
    cred_dir = tmp_path / "run-credentials-recovery"
    cred_dir.mkdir(mode=0o700)
    secret_file = cred_dir / "pm-feishu-agent-app-secret"
    secret_file.write_text("ephemeral-agent-secret-fixture\n", encoding="utf-8")
    secret_file.chmod(0o400)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    app_config.reload_config()
    agent_report = app_config.validate_deploy_config(require_secure_feishu=True)
    assert agent_report["success"] is True, agent_report

    # Notifications OFF without any credentials (linux_service_pm) succeeds.
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("PM_REQUIRE_SECURE_FEISHU_CREDENTIALS", raising=False)
    monkeypatch.setattr(app_config, "_cached_config", None)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(notif_off_cfg))
    app_config.reload_config()
    local_report = app_config.validate_deploy_config(require_secure_feishu=False)
    assert local_report["success"] is True, local_report
    app_config._cached_config = None
