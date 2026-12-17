"""Offline security boundary, dual-socket server, auth/CIDR, scope, and online-quiesce tests."""
from __future__ import annotations

import argparse
import asyncio
import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib import error as urllib_error
from urllib import request as urllib_request

from fastapi.testclient import TestClient
import pytest
import uvicorn

from scripts import export_lynx_openapi, export_om_openapi, serve as serve_script
from src import config
from src.app.futu_refresh_worker import FutuRefreshWorker
from src.app.operation_state_store import OperationStateStore
from src.process_lock import host_quiesce_shared
from src.service.application import PortfolioService
from src.service.auth import LynxAuthConfig, PM_LYNX_API_VERSION
from src.service.bind import (
    is_ip_in_cidrs,
    is_loopback_client,
    parse_allowed_cidrs,
    validate_lynx_bind_host,
)
from src.service.http import create_app
from src.storage.sqlite.backup import BackupQuiesceError, backup_consistent_recovery, init_sqlite_storage
from src.storage.sqlite.storage import SqliteStorage


ROOT = Path(__file__).resolve().parents[1]
WRITE_TOKEN = "lynx-write-primary-secret-token-01"
WRITE_TOKEN_SECONDARY = "lynx-write-secondary-secret-token-02"
READ_TOKEN = "lynx-read-only-secret-token-03"


def _seed_sqlite_runtime(tmp_path: Path, monkeypatch) -> tuple[Path, SqliteStorage, PortfolioService]:
    data_dir = tmp_path / "data"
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
    monkeypatch.delenv("PM_LYNX_API_TOKEN", raising=False)
    monkeypatch.delenv("PM_LYNX_API_SECONDARY_TOKEN", raising=False)
    monkeypatch.delenv("PM_LYNX_API_READ_TOKEN", raising=False)
    monkeypatch.delenv("PM_LYNX_API_READ_SECONDARY_TOKEN", raising=False)
    monkeypatch.delenv("PM_LYNX_API_ALLOWED_CIDRS", raising=False)
    monkeypatch.delenv("PM_BACKUP_ONLINE_QUIESCE_ENABLED", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("PM_CREDENTIAL_BACKEND", raising=False)
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    monkeypatch.setattr(config, "_cached_config", None)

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
    storage.accounts.create_account(
        account_id="lx",
        display_name="LX Main",
        sync_mode="manual",
        nav_enabled=True,
    )
    op_store = OperationStateStore(db_path=data_dir / "pm_operation_state.sqlite3")
    service = PortfolioService(storage=storage, operation_state_store=op_store)
    return data_dir, storage, service


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib_request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(resp.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        payload = json.loads(exc.read().decode("utf-8"))
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, payload


def test_cidr_and_bind_host_helpers_handle_ipv4_mapped_and_reject_wildcards():
    assert is_loopback_client("127.0.0.1") is True
    assert is_loopback_client("::1") is True
    assert is_loopback_client("::ffff:127.0.0.1") is True
    assert is_loopback_client("100.64.0.5") is False
    assert is_loopback_client("::ffff:100.64.0.5") is False
    assert is_loopback_client("") is False

    networks = parse_allowed_cidrs(["127.0.0.1/32", "::1/128", "100.64.0.0/10"])
    assert is_ip_in_cidrs("100.64.12.34", networks) is True
    assert is_ip_in_cidrs("::ffff:100.64.12.34", networks) is True
    assert is_ip_in_cidrs("203.0.113.5", networks) is False
    assert is_ip_in_cidrs("::ffff:203.0.113.5", networks) is False
    assert is_ip_in_cidrs("not-an-ip", networks) is False

    for bad_host in ("0.0.0.0", "::", "8.8.8.8", "203.0.113.1", "example.com", ""):
        with pytest.raises(ValueError):
            validate_lynx_bind_host(bad_host)

    for good_host in ("127.0.0.1", "100.64.0.1", "10.0.0.5", "192.168.1.5", "::1", "fd7a:115c:a1e0::1"):
        assert validate_lynx_bind_host(good_host) is not None


def test_non_loopback_isolation_never_bypassed_by_allow_remote_or_forwarded_headers(tmp_path, monkeypatch):
    _, _, service = _seed_sqlite_runtime(tmp_path, monkeypatch)
    monkeypatch.setenv("PORTFOLIO_SERVICE_ALLOW_REMOTE", "true")
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")

    auth_cfg = LynxAuthConfig(
        write_tokens=(WRITE_TOKEN,),
        read_tokens=(READ_TOKEN,),
        allowed_cidrs=("127.0.0.1/32", "::1/128", "100.64.0.0/10"),
    )
    app = create_app(service=service, allow_remote=True, lynx_auth_config=auth_cfg)

    spoofed_headers = {
        "Host": "127.0.0.1:8765",
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
        "Forwarded": "for=127.0.0.1",
        "Authorization": f"Bearer {WRITE_TOKEN}",
    }

    # 1. Public IP outside allowed_cidrs is blocked on /api/lynx/v1/* with 403 REMOTE_CIDR_DENIED
    #    even with valid write token and spoofed loopback headers.
    public_client = TestClient(app, client=("203.0.113.5", 50000))
    res_public_lynx = public_client.get("/api/lynx/v1/health", headers=spoofed_headers)
    assert res_public_lynx.status_code == 403
    assert res_public_lynx.json()["error_code"] == "REMOTE_CIDR_DENIED"
    assert res_public_lynx.headers["x-pm-lynx-api-version"] == PM_LYNX_API_VERSION
    assert res_public_lynx.headers["cache-control"] == "no-store"

    # 2. Tailscale client (in allowed_cidrs) can reach /api/lynx/v1/health with valid token,
    #    but is unconditionally blocked (403 LOOPBACK_ONLY_ROUTE) on every non-Lynx route.
    ts_client = TestClient(app, client=("100.64.0.5", 50000))
    ok_lynx = ts_client.get("/api/lynx/v1/health", headers={"Authorization": f"Bearer {WRITE_TOKEN}"})
    assert ok_lynx.status_code == 200
    assert ok_lynx.json()["storage_backend"] == "sqlite"
    assert ok_lynx.headers["x-pm-lynx-api-version"] == PM_LYNX_API_VERSION
    assert ok_lynx.headers["cache-control"] == "no-store"

    loopback_only_cases = [
        ("GET", "/health"),
        ("GET", "/quality/status"),
        ("GET", "/api/v1/accounts"),
        ("GET", "/api/v1/holdings?account=lx"),
        ("POST", "/api/v1/agent/holdings/rec123/name-preview"),
        ("GET", "/accounts"),
        ("GET", "/holdings?account=lx"),
        ("GET", "/nav?account=lx"),
        ("POST", "/nav/record"),
        ("POST", "/daily-nav-job"),
        ("GET", "/report/daily?account=lx"),
        ("GET", "/internal/backup-quiesce/status"),
        ("POST", "/internal/backup-quiesce/acquire"),
    ]
    for method, path in loopback_only_cases:
        resp = ts_client.request(method, path, headers=spoofed_headers)
        assert resp.status_code == 403, (method, path, resp.text)
        body = resp.json()
        assert body["error_code"] == "LOOPBACK_ONLY_ROUTE", (method, path, body)

    # 3. Non-loopback receiving socket (server=('100.64.0.1', 8766)) blocks non-Lynx routes
    #    even when peer IP is 127.0.0.1.
    non_loopback_socket_client = TestClient(
        app,
        client=("127.0.0.1", 50000),
        base_url="http://100.64.0.1:8766",
    )
    resp_sock_health = non_loopback_socket_client.get("/health")
    assert resp_sock_health.status_code == 403
    assert resp_sock_health.json()["error_code"] == "LOOPBACK_ONLY_ROUTE"
    resp_sock_v1 = non_loopback_socket_client.get("/api/v1/accounts")
    assert resp_sock_v1.status_code == 403
    assert resp_sock_v1.json()["error_code"] == "LOOPBACK_ONLY_ROUTE"
    resp_sock_lynx = non_loopback_socket_client.get(
        "/api/lynx/v1/health",
        headers={"Authorization": f"Bearer {READ_TOKEN}"},
    )
    assert resp_sock_lynx.status_code == 200


def test_bearer_auth_rotation_systemd_credentials_and_scope_matrix(tmp_path, monkeypatch):
    _, _, service = _seed_sqlite_runtime(tmp_path, monkeypatch)

    cred_dir = tmp_path / "systemd_creds"
    cred_dir.mkdir(mode=0o700)
    (cred_dir / "pm-lynx-api-token").write_text(f"{WRITE_TOKEN}\n", encoding="utf-8")
    (cred_dir / "pm-lynx-api-secondary-token").write_text(f"{WRITE_TOKEN_SECONDARY}\n", encoding="utf-8")
    (cred_dir / "pm-lynx-api-read-token").write_text(f"{READ_TOKEN}\n", encoding="utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))

    # Inspect config redacts Lynx token credentials and never leaks plaintext.
    inspected = config.inspect_config(keys=("service.lynx_api.token", "service.lynx_api.read_token"))
    assert inspected["values"]["service.lynx_api.token"]["source"] == "credential:pm-lynx-api-token"
    assert WRITE_TOKEN not in json.dumps(inspected)
    assert READ_TOKEN not in json.dumps(inspected)

    app = create_app(service=service)
    client = TestClient(app, client=("100.64.0.9", 50000))

    # Missing, malformed, and invalid tokens -> 401 with WWW-Authenticate: Bearer
    for bad_headers, expected_code in (
        ({}, "LYNX_AUTH_REQUIRED"),
        ({"Authorization": "Basic abc"}, "LYNX_AUTH_REQUIRED"),
        ({"Authorization": "Bearer "}, "LYNX_AUTH_REQUIRED"),
        ({"Authorization": "Bearer has space"}, "LYNX_AUTH_REQUIRED"),
        ({"Authorization": "Bearer wrong-token"}, "LYNX_AUTH_INVALID"),
    ):
        resp = client.get("/api/lynx/v1/health", headers=bad_headers)
        assert resp.status_code == 401
        assert resp.json()["error_code"] == expected_code
        assert resp.headers.get("www-authenticate") == "Bearer"
        assert resp.headers.get("cache-control") == "no-store"

    # Primary and secondary write tokens both work for read & write (rotation support)
    for tok in (WRITE_TOKEN, WRITE_TOKEN_SECONDARY):
        r = client.get("/api/lynx/v1/health", headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 200

    # Read-only token allows GET reads AND POST /api/lynx/v1/groups/adhoc/overview (explicitly read scope!)
    ro_headers = {"Authorization": f"Bearer {READ_TOKEN}"}
    assert client.get("/api/lynx/v1/accounts", headers=ro_headers).status_code == 200
    assert client.get("/api/lynx/v1/groups", headers=ro_headers).status_code == 200
    adhoc_resp = client.post(
        "/api/lynx/v1/groups/adhoc/overview",
        json={"account_ids": ["lx"]},
        headers=ro_headers,
    )
    assert adhoc_resp.status_code == 200
    assert adhoc_resp.json()["composite_nav_supported"] is False

    # Read-only token is rejected (403 LYNX_SCOPE_FORBIDDEN) on ALL write routes!
    write_routes = [
        ("POST", "/api/lynx/v1/accounts", {"account_id": "newacc"}),
        ("PATCH", "/api/lynx/v1/accounts/lx", {"display_name": "Renamed"}),
        ("POST", "/api/lynx/v1/groups", {"name": "Core", "account_ids": ["lx"]}),
        ("PATCH", "/api/lynx/v1/groups/grp_1", {"name": "Core2"}),
        ("DELETE", "/api/lynx/v1/groups/grp_1?confirm=true", None),
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings",
            {
                "broker": "平安证券",
                "asset_id": "600519",
                "asset_name": "贵州茅台",
                "asset_type": "stock",
                "quantity": "10",
                "currency": "CNY",
            },
        ),
        ("PATCH", "/api/lynx/v1/holdings/hld_1", {"expected_row_version": 1, "quantity": "20"}),
        (
            "POST",
            "/api/lynx/v1/accounts/lx/holdings/batch-snapshot",
            {"broker": "平安证券", "items": [], "snapshot_as_of": "2026-06-01"},
        ),
        (
            "POST",
            "/api/lynx/v1/cash-flows",
            {
                "account": "lx",
                "broker": "平安证券",
                "flow_date": "2026-06-01",
                "amount": "1000.00",
                "currency": "CNY",
            },
        ),
        (
            "POST",
            "/api/lynx/v1/cash-flows/cf_1/fx-confirm",
            {
                "exchange_rate": "7.2",
                "rate_date": "2026-06-01",
                "rate_source": "BOC",
            },
        ),
        ("POST", "/api/lynx/v1/cash-flows/cf_1/discover", None),
        ("POST", "/api/lynx/v1/cash-flows/effects/eff_1/preview", {}),
        ("POST", "/api/lynx/v1/cash-flows/effects/eff_1/confirm", {"preview_hash": "a" * 64, "confirm": True}),
        ("POST", "/api/lynx/v1/cash-flows/effects/eff_1/recover", {}),
        ("POST", "/api/lynx/v1/accounts/lx/futu-sync", {}),
    ]
    for method, path, body in write_routes:
        resp = client.request(method, path, json=body, headers=ro_headers)
        assert resp.status_code == 403, (method, path, resp.text)
        assert resp.json()["error_code"] == "LYNX_SCOPE_FORBIDDEN", (method, path, resp.json())


def test_real_serve_py_dual_socket_and_proxy_headers_disabled(tmp_path, monkeypatch):
    _, _, service = _seed_sqlite_runtime(tmp_path, monkeypatch)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")

    port_primary = _free_loopback_port()
    port_lynx = _free_loopback_port()
    while port_lynx == port_primary:
        port_lynx = _free_loopback_port()

    # Validate resolve_listen_endpoints produces two distinct sockets for dual-socket mode
    args = argparse.Namespace(
        host="127.0.0.1",
        port=port_primary,
        allow_remote=False,
        lynx_host="127.0.0.1",
        lynx_port=port_lynx,
        reload=False,
    )
    endpoints = serve_script.resolve_listen_endpoints(args)
    assert endpoints == [("127.0.0.1", port_primary), ("127.0.0.1", port_lynx)]

    # --reload + dual-socket fails fast
    with pytest.raises(ValueError, match="dual-socket"):
        serve_script.serve_endpoints(endpoints, app=SimpleNamespace(), reload=True)

    # Confirm build_uvicorn_config enforces proxy_headers=False even when FORWARDED_ALLOW_IPS=*
    uv_cfg = serve_script.build_uvicorn_config(
        app=SimpleNamespace(),
        host="127.0.0.1",
        port=port_primary,
    )
    assert uv_cfg.proxy_headers is False
    assert uv_cfg.forwarded_allow_ips == []

    # Start ONE real uvicorn.Server serving BOTH sockets from scripts/serve.py!
    # Configure allowed_cidrs to exclude 127.0.0.1/32 to prove spoofed X-Forwarded-For: 100.64.0.5
    # CANNOT trick proxy_headers=False into accepting a real 127.0.0.1 TCP connection!
    auth_cfg = LynxAuthConfig(
        write_tokens=(WRITE_TOKEN,),
        allowed_cidrs=("100.64.0.0/10",),
    )
    app = create_app(service=service, lynx_auth_config=auth_cfg)
    sockets = [serve_script.bind_tcp_socket(h, p) for h, p in endpoints]
    server_cfg = serve_script.build_uvicorn_config(app, host="127.0.0.1", port=port_primary)
    server = uvicorn.Server(server_cfg)

    thread = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=sockets)), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started is True

        # Socket 1 (primary loopback): /health succeeds
        status1, _, body1 = _http_call(f"http://127.0.0.1:{port_primary}/health")
        assert status1 == 200
        assert body1["status"] == "ok"

        # Socket 2 (secondary Lynx socket): same single process responds!
        # Real TCP peer is 127.0.0.1, which is NOT in allowed_cidrs=['100.64.0.0/10'].
        # Spoofing X-Forwarded-For: 100.64.0.5 with FORWARDED_ALLOW_IPS=* MUST STILL BE DENIED!
        status2, headers2, body2 = _http_call(
            f"http://127.0.0.1:{port_lynx}/api/lynx/v1/health",
            headers={
                "Authorization": f"Bearer {WRITE_TOKEN}",
                "X-Forwarded-For": "100.64.0.5",
                "X-Real-IP": "100.64.0.5",
                "Forwarded": "for=100.64.0.5",
            },
        )
        assert status2 == 403
        assert body2["error_code"] == "REMOTE_CIDR_DENIED"
        assert headers2.get("x-pm-lynx-api-version") == PM_LYNX_API_VERSION

        # Now update allowed_cidrs to include loopback so Socket 2 serves Lynx cleanly
        app.state.lynx_allowed_cidrs = ("127.0.0.1/32", "100.64.0.0/10")
        status3, headers3, body3 = _http_call(
            f"http://127.0.0.1:{port_lynx}/api/lynx/v1/health",
            headers={"Authorization": f"Bearer {WRITE_TOKEN}"},
        )
        assert status3 == 200
        assert body3["api_version"] == PM_LYNX_API_VERSION
        assert headers3.get("cache-control") == "no-store"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass


def test_online_backup_quiesce_blocks_writes_pauses_worker_and_coordinates_lock(tmp_path, monkeypatch):
    data_dir, _, service = _seed_sqlite_runtime(tmp_path, monkeypatch)
    auth_cfg = LynxAuthConfig(
        write_tokens=(WRITE_TOKEN,),
        read_tokens=(READ_TOKEN,),
        allowed_cidrs=("127.0.0.1/32", "::1/128", "100.64.0.0/10"),
    )
    app = create_app(service=service, lynx_auth_config=auth_cfg)
    client = TestClient(app, client=("127.0.0.1", 50000))

    # 1. Acquire quiesce barrier via loopback internal endpoint
    acq = client.post("/internal/backup-quiesce/acquire", json={"ttl_seconds": 30, "reason": "test"})
    assert acq.status_code == 200
    lease_id = acq.json()["lease_id"]
    assert acq.json()["quiescing"] is True

    # Double acquire returns 409
    assert client.post("/internal/backup-quiesce/acquire", json={}).status_code == 409

    # 2. While quiescing, durable-refresh-requests & HTTP writes return 503 SERVICE_BACKUP_QUIESCING
    durable_resp = client.post(
        "/api/v1/futu/holdings/durable-refresh-requests",
        json={"account": "lx", "request_id": "req-quiesce-1"},
    )
    assert durable_resp.status_code == 503
    assert durable_resp.json()["error_code"] == "SERVICE_BACKUP_QUIESCING"
    assert durable_resp.headers["x-pm-api-version"] == "portfolio.api.v1"

    lynx_write_resp = client.post(
        "/api/lynx/v1/accounts",
        json={"account_id": "blocked_acc"},
        headers={"Authorization": f"Bearer {WRITE_TOKEN}"},
    )
    assert lynx_write_resp.status_code == 503
    assert lynx_write_resp.json()["error_code"] == "SERVICE_BACKUP_QUIESCING"
    assert lynx_write_resp.headers["x-pm-lynx-api-version"] == PM_LYNX_API_VERSION

    # Read routes (including POST /groups/adhoc/overview) remain available during quiesce
    health_resp = client.get("/api/lynx/v1/health", headers={"Authorization": f"Bearer {READ_TOKEN}"})
    assert health_resp.status_code == 200
    assert health_resp.json()["quiescing"] is True
    adhoc_resp = client.post(
        "/api/lynx/v1/groups/adhoc/overview",
        json={"account_ids": ["lx"]},
        headers={"Authorization": f"Bearer {READ_TOKEN}"},
    )
    assert adhoc_resp.status_code == 200

    # 3. FutuRefreshWorker pauses claiming while quiesced!
    claim_calls: list[str] = []

    class _CountingStore:
        db_path = data_dir / "pm_operation_state.sqlite3"

        def recover_futu_refreshes(self):
            claim_calls.append("recover")

        def claim_futu_refresh(self):
            claim_calls.append("claim")
            return None

    worker = FutuRefreshWorker(
        _CountingStore(),
        lambda **_kw: {"success": True},
        is_paused=app.state.backup_quiesce.is_quiescing,
    )
    t_worker = threading.Thread(target=worker.run, daemon=True)
    t_worker.start()
    try:
        time.sleep(0.25)
        assert claim_calls == [], f"worker should not claim while quiesced: {claim_calls}"
        # Release lease and confirm worker resumes claiming
        rel = client.post("/internal/backup-quiesce/release", json={"lease_id": lease_id})
        assert rel.status_code == 200
        assert rel.json()["quiescing"] is False
        deadline = time.monotonic() + 2.0
        while not claim_calls and time.monotonic() < deadline:
            time.sleep(0.05)
        assert "claim" in claim_calls
    finally:
        worker.stop.set()
        t_worker.join(timeout=3.0)

    # 4. End-to-end online consistent-recovery backup via quiesce_client succeeds & releases barrier
    out_online = tmp_path / "online_recovery_ok"
    res = backup_consistent_recovery(
        out_dir=out_online,
        data_dir=data_dir,
        quiesce_mode="online",
        timeout=5.0,
        quiesce_client=client,
    )
    assert res["success"] is True
    assert res["quiesce_mode"] == "online"
    manifest = json.loads((out_online / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["quiesce_mode"] == "online"
    # Barrier is cleanly released afterward
    assert client.get("/internal/backup-quiesce/status").json()["quiescing"] is False

    # 5. Concurrent writer in another thread/process holding host-quiesce.lock LOCK_SH causes bounded timeout & zero bundle
    out_timeout = tmp_path / "online_recovery_timeout"
    holder_acquired = threading.Event()
    holder_release = threading.Event()

    def _hold_shared_lock():
        with host_quiesce_shared(data_dir=data_dir):
            holder_acquired.set()
            holder_release.wait(timeout=5.0)

    t_holder = threading.Thread(target=_hold_shared_lock, daemon=True)
    t_holder.start()
    try:
        assert holder_acquired.wait(timeout=3.0) is True
        with pytest.raises(TimeoutError):
            backup_consistent_recovery(
                out_dir=out_timeout,
                data_dir=data_dir,
                quiesce_mode="online",
                timeout=0.15,
                quiesce_client=client,
            )
    finally:
        holder_release.set()
        t_holder.join(timeout=3.0)
    assert not out_timeout.exists()
    assert client.get("/internal/backup-quiesce/status").json()["quiescing"] is False

    # 6. Online backup over real loopback HTTP service_url succeeds too
    port = _free_loopback_port()
    sock = serve_script.bind_tcp_socket("127.0.0.1", port)
    server = uvicorn.Server(serve_script.build_uvicorn_config(app, host="127.0.0.1", port=port))
    t_srv = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    t_srv.start()
    try:
        deadline = time.monotonic() + 5.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started is True

        out_http_online = tmp_path / "online_recovery_http"
        res_http = backup_consistent_recovery(
            out_dir=out_http_online,
            data_dir=data_dir,
            quiesce_mode="online",
            timeout=5.0,
            service_url=f"http://127.0.0.1:{port}",
        )
        assert res_http["success"] is True
        assert res_http["quiesce_mode"] == "online"
        assert (out_http_online / "manifest.json").is_file()
        # Reject non-loopback service_url fail-closed
        with pytest.raises(BackupQuiesceError) as exc_non_lb:
            backup_consistent_recovery(
                out_dir=tmp_path / "online_non_lb",
                data_dir=data_dir,
                quiesce_mode="online",
                timeout=1.0,
                service_url="http://100.64.0.1:8765",
            )
        assert exc_non_lb.value.code == "ONLINE_QUIESCE_UNAVAILABLE"
    finally:
        server.should_exit = True
        t_srv.join(timeout=5.0)
        try:
            sock.close()
        except OSError:
            pass


def test_om_and_lynx_openapi_contracts_match_and_have_zero_drift():
    om_contract = ROOT / "contracts" / "om-api" / "v1.openapi.json"
    assert om_contract.read_text(encoding="utf-8") == export_om_openapi.render_contract()

    lynx_contract = ROOT / "contracts" / "lynx-api" / "v1.openapi.json"
    assert lynx_contract.read_text(encoding="utf-8") == export_lynx_openapi.render_contract()

    doc = json.loads(lynx_contract.read_text(encoding="utf-8"))
    paths = doc["paths"]
    assert all(p.startswith("/api/lynx/v1/") for p in paths)
    assert not any("record-only" in p for p in paths)
    assert "LynxBearerAuth" in doc["components"]["securitySchemes"]
    assert "LynxErrorResponse" in doc["components"]["schemas"]
    # Verify /internal/backup-quiesce/* is excluded from both OM and Lynx OpenAPI specs
    assert not any("backup-quiesce" in p for p in paths)
    om_doc = json.loads(om_contract.read_text(encoding="utf-8"))
    assert not any("backup-quiesce" in p for p in om_doc["paths"])
    assert not any(p.startswith("/api/lynx/") for p in om_doc["paths"])


def test_lynx_unconfigured_token_fails_closed_with_503(tmp_path, monkeypatch):
    _, _, service = _seed_sqlite_runtime(tmp_path, monkeypatch)
    app = create_app(service=service)
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp = client.get("/api/lynx/v1/health", headers={"Authorization": "Bearer anything"})
    assert resp.status_code == 503
    assert resp.json()["error_code"] == "LYNX_AUTH_NOT_CONFIGURED"
    assert resp.headers["x-pm-lynx-api-version"] == PM_LYNX_API_VERSION
    assert resp.headers["cache-control"] == "no-store"


def test_online_backup_fails_closed_on_invalid_quiesce_lease_across_all_clients(
    tmp_path,
    monkeypatch,
):
    """Finding 08: HTTP 200 without success=True, quiescing=True, and non-empty lease_id must fail closed."""
    from contextlib import contextmanager
    import src.storage.sqlite.backup as backup_mod

    data_dir, _, _ = _seed_sqlite_runtime(tmp_path, monkeypatch)

    invalid_payloads = [
        {"success": False, "quiescing": False},
        {"success": True, "quiescing": False, "lease_id": "quiesce_dead"},
        {"success": True, "quiescing": True, "lease_id": ""},
        {"success": True, "quiescing": True, "lease_id": "   "},
        {"success": True, "quiescing": True},
        ["unexpected_list"],
    ]

    # 1. acquire/release client
    for idx, bad_payload in enumerate(invalid_payloads):
        released: list[str] = []

        class _BadAcquireClient:
            def acquire(self, *, ttl_seconds: float, reason: str):
                return bad_payload

            def release(self, *, lease_id: str):
                released.append(lease_id)

        out_dir = tmp_path / f"bad_acquire_{idx}"
        with pytest.raises(BackupQuiesceError) as exc_info:
            backup_consistent_recovery(
                out_dir=out_dir,
                data_dir=data_dir,
                quiesce_mode="online",
                timeout=5.0,
                quiesce_client=_BadAcquireClient(),
            )
        assert exc_info.value.code == "ONLINE_QUIESCE_UNAVAILABLE"
        assert not out_dir.exists()
        assert released == [], "must never release an unestablished or empty lease_id"

    # 2. HTTP post client
    for idx, bad_payload in enumerate(invalid_payloads):
        calls: list[str] = []

        class _BadHttpClient:
            def post(self, path: str, json: dict):
                calls.append(path)
                return SimpleNamespace(status_code=200, json=lambda: bad_payload)

        out_dir = tmp_path / f"bad_http_{idx}"
        with pytest.raises(BackupQuiesceError) as exc_info:
            backup_consistent_recovery(
                out_dir=out_dir,
                data_dir=data_dir,
                quiesce_mode="online",
                timeout=5.0,
                quiesce_client=_BadHttpClient(),
            )
        assert exc_info.value.code == "ONLINE_QUIESCE_UNAVAILABLE"
        assert not out_dir.exists()
        assert calls == ["/internal/backup-quiesce/acquire"]

    # 3. Loopback urllib client
    for idx, bad_payload in enumerate(invalid_payloads):
        urls_called: list[str] = []

        @contextmanager
        def _fake_urlopen(req, timeout=None):
            urls_called.append(req.full_url)
            raw = json.dumps(bad_payload).encode("utf-8")
            yield SimpleNamespace(status=200, read=lambda: raw)

        monkeypatch.setattr(backup_mod.urllib_request, "urlopen", _fake_urlopen)
        out_dir = tmp_path / f"bad_urllib_{idx}"
        with pytest.raises(BackupQuiesceError) as exc_info:
            backup_consistent_recovery(
                out_dir=out_dir,
                data_dir=data_dir,
                quiesce_mode="online",
                timeout=5.0,
                service_url="http://127.0.0.1:8765",
            )
        assert exc_info.value.code == "ONLINE_QUIESCE_UNAVAILABLE"
        assert not out_dir.exists()
        assert urls_called == ["http://127.0.0.1:8765/internal/backup-quiesce/acquire"]


def test_online_backup_enforces_timeout_window_and_aborts_on_expired_lease(
    tmp_path,
    monkeypatch,
):
    """Finding 09: long timeout > supported window fails fast, lease expiry mid-backup aborts without bundle."""
    import scripts.pm as pm_script
    import src.service.auth as auth_mod
    import src.storage.sqlite.backup as backup_mod
    from src.service.auth import BackupQuiesceCoordinator

    data_dir, _, _ = _seed_sqlite_runtime(tmp_path, monkeypatch)
    coordinator = BackupQuiesceCoordinator()

    # 1. timeout=360 exceeds ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS (270s) -> fail fast, zero bundle, coordinator untouched
    out_360 = tmp_path / "online_360"
    with pytest.raises(BackupQuiesceError) as exc_360:
        backup_consistent_recovery(
            out_dir=out_360,
            data_dir=data_dir,
            quiesce_mode="online",
            timeout=360.0,
            quiesce_client=coordinator,
        )
    assert exc_360.value.code == "ONLINE_QUIESCE_TIMEOUT_EXCEEDED"
    assert not out_360.exists()
    assert coordinator.is_quiescing() is False

    # CLI path also rejects timeout=360 for online mode cleanly
    monkeypatch.setenv("PM_BACKUP_ONLINE_QUIESCE_ENABLED", "true")
    monkeypatch.setattr(config, "_cached_config", None)
    cli_res = pm_script.cmd_storage_backup(
        argparse.Namespace(
            mode="consistent-recovery",
            out=str(tmp_path / "cli_360"),
            quiesce_mode="online",
            timeout=360.0,
            json=True,
        )
    )
    assert cli_res["success"] is False
    assert cli_res["code"] == "ONLINE_QUIESCE_TIMEOUT_EXCEEDED"
    assert not (tmp_path / "cli_360").exists()

    # 2. Max supported online timeout (270s) gets exact TTL 300s (270 + 30 headroom) and succeeds
    seen_ttls: list[float] = []
    orig_acquire = coordinator.acquire

    def _recording_acquire(*, ttl_seconds=60.0, reason="consistent-recovery-backup"):
        seen_ttls.append(float(ttl_seconds))
        return orig_acquire(ttl_seconds=ttl_seconds, reason=reason)

    monkeypatch.setattr(coordinator, "acquire", _recording_acquire)
    out_270 = tmp_path / "online_270"
    res_270 = backup_consistent_recovery(
        out_dir=out_270,
        data_dir=data_dir,
        quiesce_mode="online",
        timeout=270.0,
        quiesce_client=coordinator,
    )
    assert res_270["success"] is True
    assert seen_ttls == [300.0]
    assert (out_270 / "manifest.json").is_file()
    assert coordinator.is_quiescing() is False

    # 3. Controllable monotonic clock: lease expires after 1st DB copy -> stops immediately before 2nd DB!
    clock = [1000.0]
    monkeypatch.setattr(auth_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(backup_mod.time, "monotonic", lambda: clock[0])

    orig_sqlite_backup = backup_mod._sqlite_backup_file
    copy_trace: list[tuple[str, bool]] = []

    def _slow_first_db_backup(src_path: Path, dst_path: Path) -> None:
        copy_trace.append((src_path.name, coordinator.is_quiescing()))
        orig_sqlite_backup(src_path, dst_path)
        # Simulate slow 1st DB copy pushing wall clock past the 40s lease (timeout=10 + 30 headroom)
        clock[0] += 41.0

    monkeypatch.setattr(backup_mod, "_sqlite_backup_file", _slow_first_db_backup)
    out_expired = tmp_path / "online_expired"
    with pytest.raises(BackupQuiesceError) as exc_exp:
        backup_consistent_recovery(
            out_dir=out_expired,
            data_dir=data_dir,
            quiesce_mode="online",
            timeout=10.0,
            quiesce_client=coordinator,
        )
    assert exc_exp.value.code == "ONLINE_QUIESCE_EXPIRED"
    assert copy_trace == [("portfolio.sqlite3", True)]
    assert not out_expired.exists()
    assert not list(tmp_path.glob(f".{out_expired.name}.staging-*"))
    assert coordinator.is_quiescing() is False

    # Host exclusive lock must be released promptly after abort
    from src.process_lock import host_quiesce_exclusive

    with host_quiesce_exclusive(data_dir=data_dir, timeout=0.5):
        pass

    # 3b. Lease expires after 2nd DB copy -> stops before 3rd DB!
    second_trace: list[tuple[str, bool]] = []

    def _slow_second_db_backup(src_path: Path, dst_path: Path) -> None:
        second_trace.append((src_path.name, coordinator.is_quiescing()))
        orig_sqlite_backup(src_path, dst_path)
        if src_path.name == "cash_flow_effects.sqlite3":
            clock[0] += 41.0

    monkeypatch.setattr(backup_mod, "_sqlite_backup_file", _slow_second_db_backup)
    out_expired_second = tmp_path / "online_expired_second"
    with pytest.raises(BackupQuiesceError) as exc_exp2:
        backup_consistent_recovery(
            out_dir=out_expired_second,
            data_dir=data_dir,
            quiesce_mode="online",
            timeout=10.0,
            quiesce_client=coordinator,
        )
    assert exc_exp2.value.code == "ONLINE_QUIESCE_EXPIRED"
    assert second_trace == [
        ("portfolio.sqlite3", True),
        ("cash_flow_effects.sqlite3", True),
    ]
    assert not out_expired_second.exists()
    assert not list(tmp_path.glob(f".{out_expired_second.name}.staging-*"))
    assert coordinator.is_quiescing() is False

    # 4. Automatic TTL recovery after abrupt process exit still works
    acq = orig_acquire(ttl_seconds=30.0, reason="crash-sim")
    assert acq["quiescing"] is True
    assert coordinator.is_quiescing() is True
    clock[0] += 31.0
    assert coordinator.is_quiescing() is False


@pytest.mark.parametrize(
    ("delay_stage", "expected_dbs"),
    [
        ("after_db1", ["portfolio.sqlite3"]),
        ("after_db2", ["portfolio.sqlite3", "cash_flow_effects.sqlite3"]),
        (
            "before_publish",
            [
                "portfolio.sqlite3",
                "cash_flow_effects.sqlite3",
                "pm_operation_state.sqlite3",
            ],
        ),
    ],
)
def test_online_backup_rejects_in_flight_status_probe_crossing_deadline(
    tmp_path,
    monkeypatch,
    delay_stage: str,
    expected_dbs: list[str],
):
    """Finding 09 follow-up: delayed status probe response crossing deadline_mono must abort immediately."""
    import src.service.auth as auth_mod
    import src.storage.sqlite.backup as backup_mod
    from src.process_lock import host_quiesce_exclusive

    data_dir, _, service = _seed_sqlite_runtime(tmp_path, monkeypatch)
    app = create_app(service)
    client = TestClient(app, client=("127.0.0.1", 50000))

    clock = [1000.0]

    class _FakeTime:
        monotonic = staticmethod(lambda: clock[0])

    monkeypatch.setattr(auth_mod, "time", _FakeTime)
    monkeypatch.setattr(backup_mod, "time", _FakeTime)

    out_dir = tmp_path / f"online_inflight_{delay_stage}"
    orig_sqlite_backup = backup_mod._sqlite_backup_file
    orig_fsync = backup_mod.os.fsync
    orig_get = client.get

    armed = False
    delayed_probe_hits = 0
    copy_trace: list[tuple[str, bool]] = []

    def _traced_sqlite_backup(src_path: Path, dst_path: Path) -> None:
        nonlocal armed
        quiescing_now = bool(orig_get("/internal/backup-quiesce/status").json()["quiescing"])
        copy_trace.append((src_path.name, quiescing_now))
        orig_sqlite_backup(src_path, dst_path)
        if delay_stage == "after_db1" and src_path.name == "portfolio.sqlite3":
            clock[0] = 1039.990
            armed = True
        elif delay_stage == "after_db2" and src_path.name == "cash_flow_effects.sqlite3":
            clock[0] = 1039.990
            armed = True

    def _traced_fsync(fd: int) -> None:
        nonlocal armed
        orig_fsync(fd)
        if delay_stage == "before_publish" and list(
            tmp_path.glob(f".{out_dir.name}.staging-*/manifest.json")
        ):
            clock[0] = 1039.990
            armed = True

    class _DelayedStatusClient:
        def post(self, url: str, *args, **kwargs):
            return client.post(url, *args, **kwargs)

        def get(self, url: str, *args, **kwargs):
            nonlocal armed, delayed_probe_hits
            resp = orig_get(url, *args, **kwargs)
            if armed and url == "/internal/backup-quiesce/status":
                armed = False
                delayed_probe_hits += 1
                payload = resp.json()
                assert resp.status_code == 200
                assert payload["quiescing"] is True
                assert payload["remaining_seconds"] == pytest.approx(0.01, abs=1e-6)
                # Response spent 20ms in flight, crossing the 1040.0s deadline before delivery
                clock[0] = 1040.010
                assert orig_get("/internal/backup-quiesce/status").json()["quiescing"] is False
            return resp

    monkeypatch.setattr(backup_mod, "_sqlite_backup_file", _traced_sqlite_backup)
    monkeypatch.setattr(backup_mod.os, "fsync", _traced_fsync)

    with pytest.raises(BackupQuiesceError) as exc_info:
        backup_consistent_recovery(
            out_dir=out_dir,
            data_dir=data_dir,
            quiesce_mode="online",
            timeout=10.0,
            quiesce_client=_DelayedStatusClient(),
        )

    assert exc_info.value.code == "ONLINE_QUIESCE_EXPIRED"
    assert delayed_probe_hits == 1
    assert copy_trace == [(db_name, True) for db_name in expected_dbs]
    assert not out_dir.exists()
    assert not list(tmp_path.glob(f".{out_dir.name}.staging-*"))
    assert orig_get("/internal/backup-quiesce/status").json()["quiescing"] is False

    # Host exclusive lock must be released promptly after abort
    with host_quiesce_exclusive(data_dir=data_dir, timeout=0.5):
        pass


def test_online_quiesce_lease_tightens_deadline_and_rejects_non_positive_remaining(monkeypatch):
    """Status probe remaining_seconds tightens deadline_mono and fails closed when <= 0 or invalid."""
    import src.storage.sqlite.backup as backup_mod
    from src.storage.sqlite.backup import _OnlineQuiesceLease

    clock = [1000.0]

    class _FakeTime:
        monotonic = staticmethod(lambda: clock[0])

    monkeypatch.setattr(backup_mod, "time", _FakeTime)

    # 1. Server-reported shorter remaining_seconds tightens local deadline_mono (never extends)
    probe_payload = {
        "success": True,
        "quiescing": True,
        "lease_id": "lease_tight",
        "remaining_seconds": 5.0,
    }
    lease = _OnlineQuiesceLease(
        {"lease_id": "lease_tight"},
        lease_id="lease_tight",
        deadline_mono=1040.0,
        status_probe=lambda: probe_payload,
    )
    clock[0] = 1005.0
    lease.assert_active()
    assert lease.deadline_mono == pytest.approx(1010.0, abs=1e-9)

    # Larger remaining_seconds must not extend tightened deadline_mono
    probe_payload["remaining_seconds"] = 99.0
    clock[0] = 1006.0
    lease.assert_active()
    assert lease.deadline_mono == pytest.approx(1010.0, abs=1e-9)

    # Reaching tightened deadline immediately expires
    clock[0] = 1010.0
    with pytest.raises(BackupQuiesceError) as exc_tight:
        lease.assert_active()
    assert exc_tight.value.code == "ONLINE_QUIESCE_EXPIRED"

    # 2. Non-positive or invalid remaining_seconds fails closed immediately
    for bad_remaining in (0, 0.0, -0.01, False, "bad", float("nan"), float("inf")):
        clock[0] = 1005.0
        bad_lease = _OnlineQuiesceLease(
            {"lease_id": "lease_bad_rem"},
            lease_id="lease_bad_rem",
            deadline_mono=1040.0,
            status_probe=lambda rem=bad_remaining: {
                "success": True,
                "quiescing": True,
                "lease_id": "lease_bad_rem",
                "remaining_seconds": rem,
            },
        )
        with pytest.raises(BackupQuiesceError) as exc_bad:
            bad_lease.assert_active()
        assert exc_bad.value.code == "ONLINE_QUIESCE_EXPIRED"
