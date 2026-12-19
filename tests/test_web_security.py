"""Offline HTTP security boundary tests for src/web/app.py and scripts/serve_web.py."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re

from fastapi.testclient import TestClient
import httpx
import pytest

from src.web.app import CSP_HEADER, create_app
from src.web.auth import AuthStore, LoginRateLimiter, SESSION_COOKIE_NAME, database_path
from src.web.config import RateLimitConfig, WebSettings
from src.web.network import NetworkPolicy


class PeerOverrideASGI:
    """Test-only ASGI wrapper that injects deterministic client peer IP and server tuple."""

    def __init__(self, app, *, client_ip: str | None = "127.0.0.1", server_ip: str = "127.0.0.1", server_port: int = 8767):
        self.app = app
        self.client_ip = client_ip
        self.server_ip = server_ip
        self.server_port = server_port

    async def __call__(self, scope, receive, send):
        patched = dict(scope)
        if patched["type"] == "http":
            patched["client"] = (self.client_ip, 51234) if self.client_ip is not None else None
            patched["server"] = (self.server_ip, self.server_port)
        await self.app(patched, receive, send)


def _make_settings(
    tmp_path: Path,
    *,
    listen_host: str = "127.0.0.1",
    port: int = 8767,
    allowed_cidrs: tuple[str, ...] = ("127.0.0.1/32", "::1/128"),
    max_failures: int = 10,
    visible_accounts: tuple[str, ...] = ("acct_primary", "acct_secondary"),
    default_account: str = "acct_primary",
) -> WebSettings:
    state_dir = tmp_path / "web-state"
    data_dir = tmp_path / "pm-data"
    return WebSettings(
        network=NetworkPolicy(listen_host=listen_host, allowed_cidrs=list(allowed_cidrs)),
        port=port,
        state_dir=state_dir,
        auth_db_path=database_path(state_dir),
        data_dir=data_dir,
        sqlite_db_path=data_dir / "portfolio.sqlite3",
        effects_db_path=data_dir / "cash_flow_effects.sqlite3",
        session_ttl_seconds=43200,
        visible_accounts=visible_accounts,
        default_account=default_account,
        rate_limit=RateLimitConfig(window_seconds=900, max_failures=max_failures, cooldown_seconds=300),
    )


def _assert_security_headers(response) -> None:
    csp = response.headers.get("content-security-policy")
    assert csp == CSP_HEADER
    assert "media-src 'self'" in csp
    assert "base-uri 'none'" in csp
    assert "base-uri 'self'" not in csp
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("referrer-policy") == "no-referrer"
    assert response.headers.get("cache-control") == "no-store"
    assert response.headers.get("x-frame-options") == "DENY"


def _extract_csrf(html: str) -> str:
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert match is not None
    return match.group(1)


def _post_json(client: TestClient, path: str, body: dict | str, *, origin: str = "http://127.0.0.1:8767", csrf: str | None = None, extra_headers: dict[str, str] | None = None):
    raw = body if isinstance(body, str) else json.dumps(body)
    headers = {
        "Content-Type": "application/json",
        "Origin": origin,
        "Content-Length": str(len(raw.encode("utf-8"))),
    }
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    if extra_headers:
        headers.update(extra_headers)
    return client.post(path, content=raw, headers=headers)


def test_peer_cidr_and_forwarded_header_spoofing_rejected(tmp_path: Path):
    settings = _make_settings(tmp_path)
    auth = AuthStore.initialize(settings.auth_db_path, "secret-123", username="user")
    app = create_app(settings, auth)

    # Disallowed direct peer with spoofed forwarding headers -> 403 FORBIDDEN_PEER everywhere
    blocked = TestClient(PeerOverrideASGI(app, client_ip="203.0.113.55"), base_url="http://127.0.0.1:8767")
    spoof_headers = {
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
        "Forwarded": "for=127.0.0.1",
        "X-Forwarded-Host": "127.0.0.1:8767",
        "X-Forwarded-Proto": "https",
    }
    for path in ("/login", "/", "/static/site.css", "/api/logout"):
        resp = blocked.get(path, headers=spoof_headers)
        assert resp.status_code == 403
        assert resp.json()["error_code"] == "FORBIDDEN_PEER"
        _assert_security_headers(resp)

    # Empty allowed_cidrs denies even loopback
    deny_settings = _make_settings(tmp_path / "deny", allowed_cidrs=())
    deny_auth = AuthStore.initialize(deny_settings.auth_db_path, "secret-123", username="user")
    deny_app = create_app(deny_settings, deny_auth)
    deny_client = TestClient(PeerOverrideASGI(deny_app, client_ip="127.0.0.1"), base_url="http://127.0.0.1:8767")
    resp = deny_client.get("/login")
    assert resp.status_code == 403
    assert resp.json()["error_code"] == "FORBIDDEN_PEER"

    # IPv4-mapped IPv6 peer permitted when 127.0.0.1/32 allowed
    mapped = TestClient(PeerOverrideASGI(app, client_ip="::ffff:127.0.0.1"), base_url="http://127.0.0.1:8767")
    ok = mapped.get("/login")
    assert ok.status_code == 200
    _assert_security_headers(ok)


def test_host_origin_docs_disabled_and_duplicate_headers(tmp_path: Path):
    settings = _make_settings(tmp_path)
    auth = AuthStore.initialize(settings.auth_db_path, "secret-123", username="user")
    app = create_app(settings, auth)
    client = TestClient(PeerOverrideASGI(app), base_url="http://127.0.0.1:8767")

    # Docs endpoints strictly 404 (requires auth first -> unauthenticated redirects; authenticated -> 404)
    login_resp = _post_json(client, "/login", {"username": "user", "password": "secret-123"})
    assert login_resp.status_code == 200
    for doc_path in ("/docs", "/redoc", "/openapi.json"):
        r = client.get(doc_path)
        assert r.status_code == 404
        assert r.json()["error_code"] == "NOT_FOUND"
        _assert_security_headers(r)

    # MagicDNS / domain Host rejected
    bad_host = client.get("/login", headers={"Host": "myhost.ts.net:8767"})
    assert bad_host.status_code == 403
    assert bad_host.json()["error_code"] == "FORBIDDEN_HOST"
    _assert_security_headers(bad_host)

    # Wrong Origin rejected on POST
    bad_origin = _post_json(client, "/login", {"username": "user", "password": "secret-123"}, origin="http://evil.example:8767")
    assert bad_origin.status_code == 403
    assert bad_origin.json()["error_code"] == "FORBIDDEN_ORIGIN"

    # Wrong Content-Type rejected on POST
    bad_ct = client.post(
        "/login",
        content='{"username":"user","password":"secret-123"}',
        headers={"Origin": "http://127.0.0.1:8767", "Content-Type": "text/plain", "Content-Length": "43"},
    )
    assert bad_ct.status_code == 403
    assert bad_ct.json()["error_code"] == "FORBIDDEN_ORIGIN"

    # Oversized Content-Length rejected with 413
    too_big = client.post(
        "/login",
        content="{}",
        headers={"Origin": "http://127.0.0.1:8767", "Content-Type": "application/json", "Content-Length": "70000"},
    )
    assert too_big.status_code == 413
    assert too_big.json()["error_code"] == "PAYLOAD_TOO_LARGE"


@pytest.mark.anyio
async def test_duplicate_host_and_origin_headers_rejected_at_asgi_level(tmp_path: Path):
    settings = _make_settings(tmp_path)
    auth = AuthStore.initialize(settings.auth_db_path, "secret-123", username="user")
    app = create_app(settings, auth)

    async def call_raw(method: str, path: str, raw_headers: list[tuple[bytes, bytes]], body: bytes = b""):
        status_holder: list[int] = []
        body_chunks: list[bytes] = []
        sent_body = False

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                status_holder.append(message["status"])
            elif message["type"] == "http.response.body":
                body_chunks.append(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": raw_headers,
            "client": ("127.0.0.1", 51234),
            "server": ("127.0.0.1", 8767),
        }
        await app(scope, receive, send)
        return status_holder[0], json.loads(b"".join(body_chunks))

    status_h, payload_h = await call_raw(
        "GET",
        "/login",
        [(b"host", b"127.0.0.1:8767"), (b"host", b"127.0.0.1:8767")],
    )
    assert status_h == 403
    assert payload_h["error_code"] == "FORBIDDEN_HOST"

    payload_bytes = b'{"username":"user","password":"secret-123"}'
    status_o, payload_o = await call_raw(
        "POST",
        "/login",
        [
            (b"host", b"127.0.0.1:8767"),
            (b"origin", b"http://127.0.0.1:8767"),
            (b"origin", b"http://evil.example"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload_bytes)).encode("ascii")),
        ],
        body=payload_bytes,
    )
    assert status_o == 403
    assert payload_o["error_code"] == "FORBIDDEN_ORIGIN"

    # F4: Non-ASCII Latin-1 superscript digit Content-Length must return 413 (never raise ValueError)
    status_unicode_cl, payload_unicode_cl = await call_raw(
        "POST",
        "/login",
        [
            (b"host", b"127.0.0.1:8767"),
            (b"origin", b"http://127.0.0.1:8767"),
            (b"content-type", b"application/json"),
            (b"content-length", b"\xb2"),
        ],
        body=payload_bytes,
    )
    assert status_unicode_cl == 413
    assert payload_unicode_cl["error_code"] == "PAYLOAD_TOO_LARGE"

    # F4: Duplicate Content-Length headers (mismatched or identical) must return 413
    status_dup_cl, payload_dup_cl = await call_raw(
        "POST",
        "/login",
        [
            (b"host", b"127.0.0.1:8767"),
            (b"origin", b"http://127.0.0.1:8767"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload_bytes)).encode("ascii")),
            (b"content-length", b"999999"),
        ],
        body=payload_bytes,
    )
    assert status_dup_cl == 413
    assert payload_dup_cl["error_code"] == "PAYLOAD_TOO_LARGE"

    status_dup_same_cl, payload_dup_same_cl = await call_raw(
        "POST",
        "/login",
        [
            (b"host", b"127.0.0.1:8767"),
            (b"origin", b"http://127.0.0.1:8767"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload_bytes)).encode("ascii")),
            (b"content-length", str(len(payload_bytes)).encode("ascii")),
        ],
        body=payload_bytes,
    )
    assert status_dup_same_cl == 413
    assert payload_dup_same_cl["error_code"] == "PAYLOAD_TOO_LARGE"


def test_login_page_never_leaks_accounts_or_auth_context(tmp_path: Path):
    """F1 regression: GET /login must never expose configured accounts, CSRF, or username."""
    settings = _make_settings(
        tmp_path,
        visible_accounts=("acct_primary", "acct_secondary"),
        default_account="acct_primary",
    )
    auth = AuthStore.initialize(settings.auth_db_path, "secret-123", username="user")
    app = create_app(settings, auth)
    client = TestClient(PeerOverrideASGI(app), base_url="http://127.0.0.1:8767")

    # 1. Unauthenticated GET /login
    unauth_login = client.get("/login")
    assert unauth_login.status_code == 200
    _assert_security_headers(unauth_login)
    for forbidden in (
        "acct_primary",
        "acct_secondary",
        "pm-default-account",
        "pm-visible-accounts",
        "csrf-token",
        "data-username",
    ):
        assert forbidden not in unauth_login.text

    # 2. Authenticate and verify GET /login STILL never exposes workspace/auth context
    login_resp = _post_json(client, "/login", {"username": "user", "password": "secret-123"})
    assert login_resp.status_code == 200

    auth_login = client.get("/login")
    assert auth_login.status_code == 200
    for forbidden in (
        "acct_primary",
        "acct_secondary",
        "pm-default-account",
        "pm-visible-accounts",
        "csrf-token",
        "data-username",
    ):
        assert forbidden not in auth_login.text

    # 3. Authenticated GET / DOES inject workspace metadata and CSRF
    home = client.get("/")
    assert home.status_code == 200
    assert '<meta name="csrf-token" content="' in home.text
    assert '<meta name="pm-default-account" content="acct_primary">' in home.text
    assert '<meta name="pm-visible-accounts" content="acct_primary,acct_secondary">' in home.text
    assert 'data-username="user"' in home.text


@pytest.mark.anyio
async def test_concurrent_login_burst_cannot_bypass_rate_limit(tmp_path: Path):
    """F2 regression: concurrent POST /login burst must not bypass cooldown or succeed after threshold."""
    settings = _make_settings(tmp_path, max_failures=3)
    auth = AuthStore.initialize(settings.auth_db_path, "Correct-Pass-99", username="user")

    login_calls = 0
    original_login = auth.login

    def counted_login(username: str, password: str, *, now: float | None = None):
        nonlocal login_calls
        login_calls += 1
        return original_login(username, password, now=now)

    auth.login = counted_login  # type: ignore[method-assign]
    app = create_app(settings, auth)
    wrapped = PeerOverrideASGI(app, client_ip="127.0.0.1", server_ip="127.0.0.1", server_port=8767)

    transport = httpx.ASGITransport(app=wrapped)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8767") as client:
        async def send_login(password: str) -> httpx.Response:
            raw = json.dumps({"username": "user", "password": password})
            return await client.post(
                "/login",
                content=raw,
                headers={
                    "Origin": "http://127.0.0.1:8767",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(raw.encode("utf-8"))),
                },
            )

        wrong_tasks = [asyncio.create_task(send_login(f"wrong-{idx}")) for idx in range(5)]
        # Allow the wrong-password burst to enter login_submit and contend on login_lock.
        await asyncio.sleep(0.015)
        valid_task = asyncio.create_task(send_login("Correct-Pass-99"))

        wrong_responses = await asyncio.gather(*wrong_tasks)
        valid_response = await valid_task

    wrong_statuses = sorted(r.status_code for r in wrong_responses)
    assert wrong_statuses == [401, 401, 429, 429, 429]
    assert valid_response.status_code == 429
    assert valid_response.json()["error_code"] == "RATE_LIMITED"
    assert int(valid_response.headers["retry-after"]) > 0
    assert SESSION_COOKIE_NAME not in valid_response.headers.get("set-cookie", "")
    assert login_calls == 3


def test_full_auth_lifecycle_csrf_cookie_flags_and_rate_limiting(tmp_path: Path):
    settings = _make_settings(tmp_path)
    auth = AuthStore.initialize(settings.auth_db_path, "init-pass-01", username="user")
    clock = [1000.0]
    limiter = LoginRateLimiter(window_seconds=900, max_failures=10, cooldown_seconds=300, clock=lambda: clock[0])
    app = create_app(settings, auth, rate_limiter=limiter)

    client1 = TestClient(PeerOverrideASGI(app, client_ip="127.0.0.1"), base_url="http://127.0.0.1:8767")
    client2 = TestClient(PeerOverrideASGI(app, client_ip="127.0.0.1"), base_url="http://127.0.0.1:8767")

    # Unauthenticated / redirects 303 -> /login; /api/* returns 401 AUTH_REQUIRED
    r_home = client1.get("/", follow_redirects=False)
    assert r_home.status_code == 303
    assert r_home.headers["location"] == "/login"
    _assert_security_headers(r_home)

    r_api = _post_json(client1, "/api/logout", {})
    assert r_api.status_code == 401
    assert r_api.json()["error_code"] == "AUTH_REQUIRED"

    # Rate limiting: 9 wrong attempts -> 401, 10th -> 429 + Retry-After: 300
    for _ in range(9):
        bad = _post_json(client1, "/login", {"username": "user", "password": "wrong"})
        assert bad.status_code == 401
        assert bad.json()["error_code"] == "INVALID_CREDENTIALS"
    blocked = _post_json(client1, "/login", {"username": "user", "password": "wrong"})
    assert blocked.status_code == 429
    assert blocked.json()["error_code"] == "RATE_LIMITED"
    assert blocked.headers.get("retry-after") == "300"

    # During cooldown, even IPv4-mapped IPv6 with correct password is blocked
    mapped_client = TestClient(PeerOverrideASGI(app, client_ip="::ffff:127.0.0.1"), base_url="http://127.0.0.1:8767")
    still_blocked = _post_json(mapped_client, "/login", {"username": "user", "password": "init-pass-01"})
    assert still_blocked.status_code == 429

    # Advance clock past cooldown
    clock[0] += 301.0

    # Login on both device 1 and device 2
    ok1 = _post_json(client1, "/login", {"username": "user", "password": "init-pass-01"})
    assert ok1.status_code == 200
    assert ok1.json() == {"success": True, "username": "user"}
    set_cookie = ok1.headers["set-cookie"]
    assert f"{SESSION_COOKIE_NAME}=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=strict" in set_cookie or "SameSite=Strict" in set_cookie
    assert "Max-Age=43200" in set_cookie
    assert "Secure" not in set_cookie

    ok2 = _post_json(client2, "/login", {"username": "user", "password": "init-pass-01"})
    assert ok2.status_code == 200

    # HTTPS scheme enables Secure cookie flag
    https_client = TestClient(PeerOverrideASGI(app, client_ip="127.0.0.1"), base_url="https://127.0.0.1:8767")
    ok_https = _post_json(https_client, "/login", {"username": "user", "password": "init-pass-01"}, origin="https://127.0.0.1:8767")
    assert ok_https.status_code == 200
    assert "Secure" in ok_https.headers["set-cookie"]

    # Fetch / and CSRF token
    home1 = client1.get("/")
    assert home1.status_code == 200
    csrf1 = _extract_csrf(home1.text)

    # Missing/wrong CSRF -> 403 CSRF_FAILED
    no_csrf = _post_json(client1, "/api/password", {"current_password": "init-pass-01", "new_password": "new-pass-02", "confirmation": "new-pass-02"})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error_code"] == "CSRF_FAILED"

    # Password mismatch -> 400 PASSWORD_MISMATCH
    mismatch = _post_json(
        client1,
        "/api/password",
        {"current_password": "init-pass-01", "new_password": "new-pass-02", "confirmation": "different"},
        csrf=csrf1,
    )
    assert mismatch.status_code == 400
    assert mismatch.json()["error_code"] == "PASSWORD_MISMATCH"

    # Wrong current password -> 401 INVALID_CREDENTIALS (session remains valid!)
    wrong_cur = _post_json(
        client1,
        "/api/password",
        {"current_password": "not-current", "new_password": "new-pass-02", "confirmation": "new-pass-02"},
        csrf=csrf1,
    )
    assert wrong_cur.status_code == 401
    assert wrong_cur.json()["error_code"] == "INVALID_CREDENTIALS"
    assert client1.get("/").status_code == 200

    # Successful password change revokes ALL devices
    changed = _post_json(
        client1,
        "/api/password",
        {"current_password": "init-pass-01", "new_password": "new-pass-02", "confirmation": "new-pass-02"},
        csrf=csrf1,
    )
    assert changed.status_code == 200
    assert changed.json() == {"success": True}

    assert client1.get("/", follow_redirects=False).status_code == 303
    assert client2.get("/", follow_redirects=False).status_code == 303

    # Old password fails, new password works, then logout revokes
    assert _post_json(client1, "/login", {"username": "user", "password": "init-pass-01"}).status_code == 401
    relogin = _post_json(client1, "/login", {"username": "user", "password": "new-pass-02"})
    assert relogin.status_code == 200
    csrf_new = _extract_csrf(client1.get("/").text)
    logout_resp = _post_json(client1, "/api/logout", {}, csrf=csrf_new)
    assert logout_resp.status_code == 200
    assert client1.get("/", follow_redirects=False).status_code == 303


def test_exception_sanitization_leaks_no_paths_sql_or_tracebacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = _make_settings(tmp_path)
    auth = AuthStore.initialize(settings.auth_db_path, "secret-123", username="user")
    app = create_app(settings, auth)
    client = TestClient(PeerOverrideASGI(app), base_url="http://127.0.0.1:8767", raise_server_exceptions=False)

    secret_path = "/private/internal/host/secret.sqlite3"
    secret_sql = "SELECT password_hash FROM users WHERE id = 1"

    def boom_os(_token: str):
        raise OSError(f"cannot open {secret_path}: {secret_sql}")

    monkeypatch.setattr(auth, "session", boom_os)
    resp = client.get("/login")
    assert resp.status_code == 503
    body = resp.text
    assert secret_path not in body
    assert secret_sql not in body
    assert "Traceback" not in body
    assert resp.json()["error_code"] == "AUTH_STORE_UNAVAILABLE"
    _assert_security_headers(resp)


def test_serve_web_uvicorn_kwargs_enforce_hardening(tmp_path: Path):
    from scripts.serve_web import build_uvicorn_kwargs

    settings = _make_settings(tmp_path)
    kwargs = build_uvicorn_kwargs(settings)
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8767
    assert kwargs["proxy_headers"] is False
    assert kwargs["forwarded_allow_ips"] == []
    assert kwargs["workers"] == 1
