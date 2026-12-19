"""Offline UI, CSP static scan, MP4 Range 206, media SHA-256, and headless Chrome E2E tests."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request

from fastapi.testclient import TestClient
import pytest
import uvicorn

from src.web.app import CSP_HEADER, create_app
from src.web.auth import AuthStore, database_path
from src.web.config import RateLimitConfig, WebSettings
from src.web.network import NetworkPolicy

ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = ROOT / "src" / "web"
CHROME_BINARY = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

EXPECTED_MP4_SHA256 = "a66a65f9c4f1f98ca8223ad850b03c8556a7fba15e89422d85f084600c0887b6"
EXPECTED_POSTER_SHA256 = "59912073108ba6e67b05126548ff674ab298385f482b4da3501e114a1020a8db"


class _PeerASGI:
    def __init__(self, app, port: int = 8767):
        self.app = app
        self.port = port

    async def __call__(self, scope, receive, send):
        patched = dict(scope)
        if patched["type"] == "http":
            patched["client"] = ("127.0.0.1", 51234)
            patched["server"] = ("127.0.0.1", self.port)
        await self.app(patched, receive, send)


def _make_app(tmp_path: Path, *, port: int = 8767):
    state_dir = tmp_path / "web-state"
    data_dir = tmp_path / "pm-data"
    settings = WebSettings(
        network=NetworkPolicy("127.0.0.1", ["127.0.0.1/32", "::1/128"]),
        port=port,
        state_dir=state_dir,
        auth_db_path=database_path(state_dir),
        data_dir=data_dir,
        sqlite_db_path=data_dir / "portfolio.sqlite3",
        effects_db_path=data_dir / "cash_flow_effects.sqlite3",
        session_ttl_seconds=43200,
        visible_accounts=("acct_primary", "acct_secondary"),
        default_account="acct_primary",
        rate_limit=RateLimitConfig(),
    )
    auth = AuthStore.initialize(settings.auth_db_path, "initial-pw-123", username="user")
    return settings, auth, create_app(settings, auth)


def test_media_assets_byte_exact_sha256_and_license():
    media_dir = WEB_ROOT / "static" / "media"
    mp4 = media_dir / "shore.mp4"
    poster = media_dir / "shore-poster.jpg"
    license_doc = media_dir / "LICENSE_SOURCE.md"

    assert hashlib.sha256(mp4.read_bytes()).hexdigest() == EXPECTED_MP4_SHA256
    assert hashlib.sha256(poster.read_bytes()).hexdigest() == EXPECTED_POSTER_SHA256
    license_text = license_doc.read_text(encoding="utf-8")
    assert "CC0 1.0" in license_text
    assert EXPECTED_MP4_SHA256 in license_text
    assert EXPECTED_POSTER_SHA256 in license_text


def test_templates_and_static_strict_csp_and_sanitization_scan():
    # 1. Templates: zero inline script bodies, zero on*=, zero style=, zero external CDN, zero proto-bar
    for template in sorted((WEB_ROOT / "templates").glob("*.html")):
        content = template.read_text(encoding="utf-8")
        # Every <script> tag must have a local src and empty body
        for match in re.finditer(r"<script([^>]*)>(.*?)</script>", content, re.IGNORECASE | re.DOTALL):
            attrs, body = match.group(1), match.group(2)
            assert 'src="/static/' in attrs, f"non-local script in {template.name}"
            assert body.strip() == "", f"inline script body in {template.name}"
        assert not re.search(r"\bon[a-z]+\s*=", content, re.IGNORECASE), f"inline event handler in {template.name}"
        assert not re.search(r'\bstyle\s*=\s*["\']', content, re.IGNORECASE), f"inline style attr in {template.name}"
        assert "http://" not in content and "https://" not in content, f"external URL in {template.name}"
        assert "data:" not in content, f"data URI in {template.name}"
        for proto_token in ("proto-bar", "原型预览", "data-preview", "motion-toggle", "applyPreview"):
            assert proto_token not in content, f"prototype remnant {proto_token!r} in {template.name}"

    # 2. site.js: zero innerHTML/outerHTML/insertAdjacentHTML/element.style/eval/proto remnants
    js_content = (WEB_ROOT / "static" / "site.js").read_text(encoding="utf-8")
    for forbidden_js in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        ".style.",
        "setAttribute('style'",
        'setAttribute("style"',
        "eval(",
        "new Function",
        "proto-bar",
        "applyPreview",
        "data-preview",
    ):
        assert forbidden_js not in js_content, f"forbidden JS pattern {forbidden_js!r} in site.js"

    # 3. CSS: zero external URLs or proto-bar classes
    for css_file in sorted((WEB_ROOT / "static").glob("*.css")):
        css = css_file.read_text(encoding="utf-8")
        assert "http://" not in css and "https://" not in css
        assert "proto-bar" not in css

    # 4. Zero hardcoded private host paths across src/web/**, scripts/serve_web.py, tests/test_web_*.py
    private_path_re = re.compile(r"/(?:Users|home)/[a-zA-Z0-9._-]+/")
    scan_paths = [
        *WEB_ROOT.rglob("*.py"),
        *WEB_ROOT.rglob("*.html"),
        *WEB_ROOT.rglob("*.css"),
        *WEB_ROOT.rglob("*.js"),
        ROOT / "scripts" / "serve_web.py",
        *(ROOT / "tests").glob("test_web_*.py"),
    ]
    for path in scan_paths:
        text = path.read_text(encoding="utf-8")
        assert not private_path_re.search(text), f"private host path found in {path}"


def test_login_page_shell_and_mp4_range_206_response(tmp_path: Path):
    _, _, app = _make_app(tmp_path)
    client = TestClient(_PeerASGI(app), base_url="http://127.0.0.1:8767")

    # Login page HTML & CSP
    resp = client.get("/login")
    assert resp.status_code == 200
    assert resp.headers["content-security-policy"] == CSP_HEADER
    html = resp.text
    assert "Mino" in html
    assert 'poster="/static/media/shore-poster.jpg"' in html
    assert 'src="/static/media/shore.mp4"' in html
    assert "autoplay muted loop playsinline" in html
    assert "proto-bar" not in html
    assert "原型预览" not in html
    # F1: GET /login must never expose configured accounts, CSRF, or username
    for forbidden in (
        "acct_primary",
        "acct_secondary",
        "pm-default-account",
        "pm-visible-accounts",
        "csrf-token",
        "data-username",
    ):
        assert forbidden not in html

    # Static MP4 supports HTTP Range 206 Partial Content for iOS Safari / Chrome
    mp4_bytes = (WEB_ROOT / "static" / "media" / "shore.mp4").read_bytes()
    range_resp = client.get("/static/media/shore.mp4", headers={"Range": "bytes=0-1023"})
    assert range_resp.status_code == 206
    assert range_resp.headers.get("accept-ranges") == "bytes"
    assert range_resp.headers.get("content-range") == f"bytes 0-1023/{len(mp4_bytes)}"
    assert range_resp.headers.get("content-type") == "video/mp4"
    assert range_resp.content == mp4_bytes[:1024]
    assert "media-src 'self'" in range_resp.headers["content-security-policy"]

    # Middle range slice matches exact bytes
    mid_resp = client.get("/static/media/shore.mp4", headers={"Range": "bytes=1024-2047"})
    assert mid_resp.status_code == 206
    assert mid_resp.content == mp4_bytes[1024:2048]

    # Out-of-bounds range -> 416
    oob_resp = client.get("/static/media/shore.mp4", headers={"Range": f"bytes={len(mp4_bytes) + 10}-"})
    assert oob_resp.status_code == 416

    # Authenticated / renders clean Mino placeholder shell
    login_body = json.dumps({"username": "user", "password": "initial-pw-123"})
    login_resp = client.post(
        "/login",
        content=login_body,
        headers={
            "Origin": "http://127.0.0.1:8767",
            "Content-Type": "application/json",
            "Content-Length": str(len(login_body)),
        },
    )
    assert login_resp.status_code == 200
    shell = client.get("/")
    assert shell.status_code == 200
    assert "Mino" in shell.text
    assert "组合业务页待接入" in shell.text
    assert 'id="password-dialog"' in shell.text
    assert 'id="logout-btn"' in shell.text
    assert 'data-username="user"' in shell.text
    assert '<meta name="pm-default-account" content="acct_primary">' in shell.text
    assert '<meta name="pm-visible-accounts" content="acct_primary,acct_secondary">' in shell.text
    assert '<meta name="csrf-token" content="' in shell.text

    # Authenticated GET /login still never exposes workspace metadata or CSRF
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


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason="local Google Chrome binary not available")
def test_headless_chrome_e2e_video_login_password_change_and_zero_csp_errors(tmp_path: Path):
    import websockets

    web_port = _find_free_port()
    cdp_port = _find_free_port()
    _, _, app = _make_app(tmp_path, port=web_port)

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=web_port,
        proxy_headers=False,
        forwarded_allow_ips=[],
        access_log=False,
        log_level="error",
    )
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    # Wait for server socket
    base_url = f"http://127.0.0.1:{web_port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/login", timeout=1.0) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.1)
    else:
        server.should_exit = True
        pytest.fail("Mino Web Uvicorn server failed to start in time")

    chrome_profile = tempfile.mkdtemp(prefix="mino-chrome-e2e-")
    chrome_proc = subprocess.Popen(
        [
            str(CHROME_BINARY),
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--autoplay-policy=no-user-gesture-required",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={chrome_profile}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        # Wait for Chrome CDP endpoint
        ws_url = None
        cdp_deadline = time.monotonic() + 10.0
        while time.monotonic() < cdp_deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.0) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                page_target = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                if page_target:
                    ws_url = page_target["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.1)
        assert ws_url is not None, "Chrome CDP target did not become ready"

        async def run_flow() -> dict[str, object]:
            console_errors: list[str] = []
            runtime_exceptions: list[str] = []
            csp_violations: list[dict] = []
            msg_id = 0

            async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
                async def send_cmd(method: str, params: dict | None = None) -> dict:
                    nonlocal msg_id
                    msg_id += 1
                    cid = msg_id
                    await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                    while True:
                        raw = await ws.recv()
                        msg = json.loads(raw)
                        if msg.get("id") == cid:
                            if "error" in msg:
                                raise RuntimeError(f"CDP error for {method}: {msg['error']}")
                            return msg.get("result", {})
                        ev_method = msg.get("method")
                        ev_params = msg.get("params", {})
                        if ev_method == "Runtime.consoleAPICalled" and ev_params.get("type") == "error":
                            args_text = " ".join(str(a.get("value", a.get("description", ""))) for a in ev_params.get("args", []))
                            console_errors.append(args_text)
                        elif ev_method == "Runtime.exceptionThrown":
                            runtime_exceptions.append(str(ev_params))
                        elif ev_method == "Log.entryAdded":
                            entry = ev_params.get("entry", {})
                            if entry.get("level") == "error":
                                # Ignore expected HTTP 401/403 network status logs when testing wrong password
                                text = str(entry.get("text", ""))
                                if "status of 401" not in text:
                                    console_errors.append(text)

                async def eval_js(expr: str):
                    res = await send_cmd(
                        "Runtime.evaluate",
                        {"expression": expr, "awaitPromise": True, "returnByValue": True},
                    )
                    if "exceptionDetails" in res:
                        raise AssertionError(f"JS exception: {res['exceptionDetails']}")
                    return res.get("result", {}).get("value")

                async def wait_until(expr: str, timeout: float = 8.0):
                    end = time.monotonic() + timeout
                    while time.monotonic() < end:
                        val = await eval_js(expr)
                        if val:
                            return val
                        await asyncio.sleep(0.1)
                    raise AssertionError(f"Timed out waiting for condition: {expr}")

                await send_cmd("Page.enable")
                await send_cmd("Runtime.enable")
                await send_cmd("Log.enable")
                await send_cmd("Network.enable")

                # Track any securitypolicyviolation across navigations
                await send_cmd(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": (
                            "window.__cspViolations = [];"
                            "document.addEventListener('securitypolicyviolation', function(e) {"
                            "  window.__cspViolations.push({violated: e.violatedDirective, blocked: e.blockedURI});"
                            "});"
                        )
                    },
                )

                # 1. Load /login and verify ocean video decodes + poster loads + no proto-bar
                await send_cmd("Page.navigate", {"url": f"{base_url}/login"})
                await wait_until("document.readyState === 'complete' && !!document.getElementById('bg-video')")
                video_info = await wait_until(
                    "(() => { const v = document.getElementById('bg-video'); "
                    "const img = document.querySelector('.login-bg-poster'); "
                    "if (!v || !img) return null; "
                    "if (v.readyState >= 2 && v.videoWidth > 0 && img.complete && img.naturalWidth > 0) { "
                    "  return { readyState: v.readyState, vw: v.videoWidth, vh: v.videoHeight, "
                    "           pw: img.naturalWidth, ph: img.naturalHeight, err: v.error ? v.error.code : null, "
                    "           hasProtoBar: !!document.querySelector('.proto-bar') }; "
                    "} return null; })()",
                    timeout=10.0,
                )
                assert video_info["vw"] == 1280
                assert video_info["vh"] == 720
                assert video_info["pw"] == 1280
                assert video_info["err"] is None
                assert video_info["hasProtoBar"] is False
                csp_violations.extend(await eval_js("window.__cspViolations || []"))

                # 2. Password show/hide toggle
                toggled = await eval_js(
                    "(() => { const btn = document.getElementById('toggle-pw'); const inp = document.getElementById('password'); "
                    "btn.click(); const afterShow = inp.type; btn.click(); return [afterShow, inp.type]; })()"
                )
                assert toggled == ["text", "password"]

                # 3. Wrong password -> 401 inline error notice
                await eval_js(
                    "(() => { document.getElementById('username').value = 'user'; "
                    "document.getElementById('password').value = 'wrong-pw'; "
                    "document.getElementById('login-form').requestSubmit(); })()"
                )
                err_msg = await wait_until(
                    "(() => { const n = document.getElementById('notice-area'); "
                    "return (n && !n.hidden) ? document.getElementById('notice-text').textContent : ''; })()"
                )
                assert "不正确" in err_msg

                # 4. Correct login -> lands on /
                await eval_js(
                    "(() => { document.getElementById('password').value = 'initial-pw-123'; "
                    "document.getElementById('login-form').requestSubmit(); })()"
                )
                await wait_until("window.location.pathname === '/' && document.body && document.body.dataset.page === 'workspace'")
                shell_user = await eval_js("document.getElementById('current-username').textContent")
                assert shell_user == "user"
                csp_violations.extend(await eval_js("window.__cspViolations || []"))

                # 5. Capture current session cookie before password change so we verify old session revocation
                cookies_before = await send_cmd("Network.getCookies", {"urls": [base_url]})
                old_session_cookie = next(
                    (c for c in cookies_before.get("cookies", []) if c["name"] == "pm_web_session"),
                    None,
                )
                assert old_session_cookie is not None

                # 6. Open password dialog, submit wrong current password -> stays on / inside dialog
                await eval_js(
                    "(() => { document.getElementById('open-password-btn').click(); "
                    "document.getElementById('current-password').value = 'wrong-current'; "
                    "document.getElementById('new-password').value = 'updated-pw-456'; "
                    "document.getElementById('confirm-password').value = 'updated-pw-456'; "
                    "document.getElementById('password-form').requestSubmit(); })()"
                )
                pw_err = await wait_until(
                    "(() => { const n = document.getElementById('pw-notice'); "
                    "return (n && !n.hidden) ? document.getElementById('pw-notice-text').textContent : ''; })()"
                )
                assert "当前密码不正确" in pw_err
                assert await eval_js("window.location.pathname === '/' && document.getElementById('password-dialog').open") is True

                # 7. Submit valid password change -> redirects to /login?password=changed
                await eval_js(
                    "(() => { document.getElementById('current-password').value = 'initial-pw-123'; "
                    "document.getElementById('password-form').requestSubmit(); })()"
                )
                await wait_until("window.location.pathname === '/login' && window.location.search.includes('password=changed')")
                changed_notice = await wait_until(
                    "(() => { const n = document.getElementById('notice-area'); "
                    "return (n && !n.hidden) ? document.getElementById('notice-text').textContent : ''; })()"
                )
                assert "密码已修改" in changed_notice
                csp_violations.extend(await eval_js("window.__cspViolations || []"))

                # 8. Re-inject old session cookie and verify old session is rejected (303 -> /login)
                await send_cmd(
                    "Network.setCookie",
                    {
                        "name": "pm_web_session",
                        "value": old_session_cookie["value"],
                        "url": base_url,
                        "path": "/",
                        "httpOnly": True,
                    },
                )
                await send_cmd("Page.navigate", {"url": f"{base_url}/"})
                await wait_until("window.location.pathname === '/login' && document.readyState === 'complete'")

                # 9. Re-login with NEW password -> lands on /
                await eval_js(
                    "(() => { document.getElementById('username').value = 'user'; "
                    "document.getElementById('password').value = 'updated-pw-456'; "
                    "document.getElementById('login-form').requestSubmit(); })()"
                )
                await wait_until("window.location.pathname === '/' && document.body && document.body.dataset.page === 'workspace'")
                csp_violations.extend(await eval_js("window.__cspViolations || []"))

                # 10. Logout -> returns to /login
                await eval_js("document.getElementById('logout-btn').click()")
                await wait_until("window.location.pathname === '/login' && document.readyState === 'complete'")
                csp_violations.extend(await eval_js("window.__cspViolations || []"))

                return {
                    "video": video_info,
                    "console_errors": console_errors,
                    "runtime_exceptions": runtime_exceptions,
                    "csp_violations": csp_violations,
                }

        result = asyncio.run(run_flow())
        assert result["console_errors"] == [], f"Unexpected console errors: {result['console_errors']}"
        assert result["runtime_exceptions"] == [], f"Unexpected JS exceptions: {result['runtime_exceptions']}"
        assert result["csp_violations"] == [], f"Unexpected CSP violations: {result['csp_violations']}"
    finally:
        chrome_proc.terminate()
        try:
            chrome_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            chrome_proc.kill()
        server.should_exit = True
        server_thread.join(timeout=5)
        import shutil
        shutil.rmtree(chrome_profile, ignore_errors=True)
