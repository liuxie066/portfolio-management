"""Offline tests enforcing zero heavy dependency imports and zero business DB mutation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_MODULES = (
    "src.config",
    "src.app",
    "src.service.application",
    "src.pricing",
    "src.feishu",
    "futu",
    "lark_oapi",
    "requests",
    "jsonschema",
)


def test_zero_heavy_dependency_imports_in_fresh_python_process(tmp_path: Path):
    """Run full web import + FastAPI auth/static/range cycle in an isolated Python process."""
    state_dir = tmp_path / "web-state"
    data_dir = tmp_path / "business-data"
    data_dir.mkdir()
    business_db = data_dir / "portfolio.sqlite3"
    conn = sqlite3.connect(business_db)
    try:
        conn.execute("CREATE TABLE accounts (account_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO accounts VALUES ('acct_a')")
        conn.commit()
    finally:
        conn.close()

    before_sha = hashlib.sha256(business_db.read_bytes()).hexdigest()
    before_mtime = business_db.stat().st_mtime_ns

    script = f"""
import json, re, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, {str(ROOT)!r})

import src.web
import src.web.network
import src.web.config
import src.web.auth
import src.web.app
import scripts.serve_web

from src.web.config import load_web_settings
from src.web.auth import AuthStore
from src.web.app import create_app

settings = load_web_settings(
    environ={{
        "PM_WEB_STATE_DIR": {str(state_dir)!r},
        "PM_DATA_DIR": {str(data_dir)!r},
    }},
    repo_root=Path({str(ROOT)!r}),
)
auth = AuthStore.initialize(settings.auth_db_path, "pw-zero-heavy-1", username="user")
app = create_app(settings, auth)

class _Peer:
    def __init__(self, inner):
        self.inner = inner
    async def __call__(self, scope, receive, send):
        s = dict(scope)
        if s["type"] == "http":
            s["client"] = ("127.0.0.1", 50000)
            s["server"] = ("127.0.0.1", settings.port)
        await self.inner(s, receive, send)

client = TestClient(_Peer(app), base_url=f"http://127.0.0.1:{{settings.port}}")
assert client.get("/login").status_code == 200
assert client.get("/static/media/shore.mp4", headers={{"Range": "bytes=0-63"}}).status_code == 206

body = json.dumps({{"username": "user", "password": "pw-zero-heavy-1"}})
r = client.post(
    "/login",
    content=body,
    headers={{
        "Origin": f"http://127.0.0.1:{{settings.port}}",
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
    }},
)
assert r.status_code == 200
home = client.get("/")
assert home.status_code == 200
csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', home.text).group(1)

logout_r = client.post(
    "/api/logout",
    content="{{}}",
    headers={{
        "Origin": f"http://127.0.0.1:{{settings.port}}",
        "Content-Type": "application/json",
        "Content-Length": "2",
        "X-CSRF-Token": csrf,
    }},
)
assert logout_r.status_code == 200

loaded = sorted(sys.modules.keys())
print(json.dumps({{"loaded": loaded}}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    loaded = set(json.loads(proc.stdout)["loaded"])

    violations = [
        mod
        for mod in FORBIDDEN_MODULES
        if mod in loaded or any(name.startswith(mod + ".") for name in loaded)
    ]
    assert violations == [], f"Forbidden heavy modules imported: {violations}"

    # Verify business portfolio.sqlite3 was untouched (zero write)
    assert hashlib.sha256(business_db.read_bytes()).hexdigest() == before_sha
    assert business_db.stat().st_mtime_ns == before_mtime


def test_pm_web_auth_init_imports_zero_heavy_modules(tmp_path: Path):
    state_dir = tmp_path / "cli-state"
    data_dir = tmp_path / "cli-data"

    script = f"""
import getpass, json, sys
sys.path.insert(0, {str(ROOT)!r})
from scripts import pm as pm_cli

answers = iter(["cli-pass-01", "cli-pass-01"])
getpass.getpass = lambda _p="": next(answers)

rc = pm_cli.main([
    "web", "auth", "init",
    "--username", "user",
    "--state-dir", {str(state_dir)!r},
    "--json",
])
assert rc == 0
print(json.dumps({{"loaded": sorted(sys.modules.keys())}}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env={"PATH": "", "PM_DATA_DIR": str(data_dir)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip().startswith('{"loaded"')]
    assert lines, proc.stdout
    loaded = set(json.loads(lines[-1])["loaded"])
    violations = [
        mod
        for mod in FORBIDDEN_MODULES
        if mod in loaded or any(name.startswith(mod + ".") for name in loaded)
    ]
    assert violations == [], f"Forbidden heavy modules imported by pm web auth init: {violations}"
