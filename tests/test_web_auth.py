"""Offline unit tests for src/web/auth.py and `pm web auth init`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import threading

import pytest

from src.web.auth import (
    ALGORITHM,
    AuthError,
    AuthStore,
    AuthStoreAlreadyInitializedError,
    InvalidCredentialsError,
    InvalidPasswordError,
    LoginRateLimiter,
    SessionExpiredError,
    database_path,
)


def test_initialize_creates_scrypt_v1_with_permissions_and_no_plaintext(tmp_path: Path):
    state_dir = tmp_path / "web-state"
    db_path = database_path(state_dir)
    secret_pw = "Phase1-Strong-Pass!2026"

    store = AuthStore.initialize(db_path, secret_pw, username="operator")

    assert store.path.exists()
    assert stat.S_IMODE(state_dir.lstat().st_mode) == 0o700
    assert stat.S_IMODE(db_path.parent.lstat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.lstat().st_mode) == 0o600

    raw_bytes = store.path.read_bytes()
    assert secret_pw.encode("utf-8") not in raw_bytes

    conn = sqlite3.connect(store.path)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM users").fetchone()
        assert row is not None
        assert row["username"] == "operator"
        assert row["algorithm"] == ALGORITHM
        assert len(row["salt"]) == 16
        assert len(row["password_hash"]) == 32
    finally:
        conn.close()

    # Random salt differs across separate initializations.
    other_db = database_path(tmp_path / "web-state-2")
    other_store = AuthStore.initialize(other_db, secret_pw, username="operator")
    c1 = sqlite3.connect(store.path)
    c2 = sqlite3.connect(other_store.path)
    try:
        r1 = c1.execute("SELECT salt, password_hash FROM users").fetchone()
        r2 = c2.execute("SELECT salt, password_hash FROM users").fetchone()
        assert r1[0] != r2[0]
        assert r1[1] != r2[1]
    finally:
        c1.close()
        c2.close()


def test_initialize_refuses_overwrite(tmp_path: Path):
    db_path = database_path(tmp_path / "web-state")
    AuthStore.initialize(db_path, "first-password", username="user")

    with pytest.raises(AuthStoreAlreadyInitializedError):
        AuthStore.initialize(db_path, "second-password", username="user")

    with pytest.raises(AuthStoreAlreadyInitializedError):
        AuthStore.initialize(db_path, "first-password", username="user")


def test_symlink_and_hardlink_protections(tmp_path: Path):
    # 1. Symlink state_dir rejected
    real_dir = tmp_path / "real-state"
    real_dir.mkdir()
    link_state = tmp_path / "link-state"
    link_state.symlink_to(real_dir)
    with pytest.raises(AuthError):
        AuthStore.initialize(database_path(link_state), "valid-pw")

    # 2. Symlink auth dir rejected
    state2 = tmp_path / "state-2"
    state2.mkdir()
    real_auth = tmp_path / "real-auth"
    real_auth.mkdir()
    (state2 / "auth").symlink_to(real_auth)
    with pytest.raises(AuthError):
        AuthStore.initialize(database_path(state2), "valid-pw")

    # 3. Symlink auth.sqlite3 rejected
    state3 = tmp_path / "state-3"
    (state3 / "auth").mkdir(parents=True)
    target_file = tmp_path / "outside.sqlite3"
    target_file.write_bytes(b"")
    (state3 / "auth" / "auth.sqlite3").symlink_to(target_file)
    with pytest.raises(AuthError):
        AuthStore.initialize(database_path(state3), "valid-pw")

    # 4. Hardlink auth.sqlite3 rejected both on open and re-init
    state4 = tmp_path / "state-4"
    db4 = database_path(state4)
    AuthStore.initialize(db4, "valid-pw")
    hardlink = tmp_path / "hardlink.sqlite3"
    os.link(db4, hardlink)
    with pytest.raises(AuthError):
        AuthStore(db4)


def test_login_expiry_logout_and_unknown_user_verifies(tmp_path: Path):
    db_path = database_path(tmp_path / "web-state")
    store = AuthStore.initialize(db_path, "init-pass-123", username="user", session_ttl_seconds=43200)

    # Nonexistent user returns None and runs constant-time verify path.
    assert AuthStore.verifies(None, "init-pass-123") is False
    assert store.login("nonexistent", "init-pass-123", now=1000.0) is None
    assert store.login("user", "wrong-pass", now=1000.0) is None

    token = store.login("user", "init-pass-123", now=1000.0)
    assert token is not None
    session = store.session(token, now=1000.0 + 43199.0)
    assert session is not None
    assert session["username"] == "user"
    assert isinstance(session["csrf"], str) and len(session["csrf"]) >= 32

    # Expired exactly at 12h boundary.
    assert store.session(token, now=1000.0 + 43200.0) is None

    # Logout revokes session immediately.
    token2 = store.login("user", "init-pass-123", now=2000.0)
    assert token2 is not None
    assert store.session(token2, now=2001.0) is not None
    store.logout(token2)
    assert store.session(token2, now=2001.0) is None


def test_change_password_revokes_all_devices_and_validates_inputs(tmp_path: Path):
    db_path = database_path(tmp_path / "web-state")
    store = AuthStore.initialize(db_path, "old-pass-123", username="user")

    dev1 = store.login("user", "old-pass-123", now=1000.0)
    dev2 = store.login("user", "old-pass-123", now=1001.0)
    assert dev1 and dev2

    with pytest.raises(InvalidCredentialsError):
        store.change_password(dev1, "wrong-current", "new-pass-456", now=1002.0)

    # Failed password change must keep both sessions alive.
    assert store.session(dev1, now=1003.0) is not None
    assert store.session(dev2, now=1003.0) is not None

    with pytest.raises(InvalidPasswordError):
        store.change_password(dev1, "old-pass-123", "", now=1004.0)

    with pytest.raises(InvalidPasswordError):
        store.change_password(dev1, "old-pass-123", "x" * 1025, now=1004.0)

    with pytest.raises(SessionExpiredError):
        store.change_password("invalid-token", "old-pass-123", "new-pass-456", now=1004.0)

    store.change_password(dev1, "old-pass-123", "new-pass-456", now=1005.0)
    assert store.session(dev1, now=1006.0) is None
    assert store.session(dev2, now=1006.0) is None
    assert store.login("user", "old-pass-123", now=1007.0) is None
    assert store.login("user", "new-pass-456", now=1007.0) is not None


def test_concurrent_login_and_change_password_serialization(tmp_path: Path):
    db_path = database_path(tmp_path / "web-state")
    store = AuthStore.initialize(db_path, "old-secret-1", username="user")
    active_token = store.login("user", "old-secret-1")
    assert active_token is not None

    issued_tokens: list[str] = []
    barrier = threading.Barrier(3)

    def try_old_login() -> None:
        barrier.wait()
        tok = store.login("user", "old-secret-1")
        if tok is not None:
            issued_tokens.append(tok)

    def do_change_password() -> None:
        barrier.wait()
        store.change_password(active_token, "old-secret-1", "new-secret-2")

    t1 = threading.Thread(target=try_old_login)
    t2 = threading.Thread(target=try_old_login)
    t3 = threading.Thread(target=do_change_password)
    t1.start()
    t2.start()
    t3.start()
    t1.join()
    t2.join()
    t3.join()

    # Regardless of scheduling order, after change_password finishes, NO old-password session survives.
    assert store.session(active_token) is None
    for tok in issued_tokens:
        assert store.session(tok) is None
    assert store.login("user", "new-secret-2") is not None


def test_login_rate_limiter_sliding_window_cooldown_and_1024_eviction():
    now = [1000.0]
    limiter = LoginRateLimiter(
        window_seconds=900,
        max_failures=10,
        cooldown_seconds=300,
        max_keys=1024,
        clock=lambda: now[0],
    )

    ip = "198.51.100.10"
    for i in range(9):
        assert limiter.record_failure(ip) == 0, f"unexpected block at attempt {i + 1}"
        assert limiter.check(ip) == 0

    # 10th failure triggers 300s cooldown.
    assert limiter.record_failure(ip) == 300
    assert limiter.check(ip) == 300

    now[0] += 120.0
    assert limiter.check(ip) == 180

    # Cooldown finishes after 300s.
    now[0] += 181.0
    assert limiter.check(ip) == 0

    # Success clears failure history.
    assert limiter.record_failure(ip) == 0
    limiter.record_success(ip)
    for _ in range(9):
        assert limiter.record_failure(ip) == 0
    assert limiter.check(ip) == 0

    # Sliding window expiry drops old failures.
    now[0] += 901.0
    assert limiter.record_failure(ip) == 0

    # Bounded 1024-key capacity: expired entries purged first, then earliest-expiry evicted.
    base_clock = [5000.0]
    bounded = LoginRateLimiter(
        window_seconds=900,
        max_failures=10,
        cooldown_seconds=300,
        max_keys=1024,
        clock=lambda: base_clock[0],
    )
    for idx in range(1024):
        base_clock[0] += 0.01
        bounded.record_failure(f"198.51.{idx // 256}.{idx % 256}")
    assert bounded.tracked_key_count() == 1024

    # Adding 1025th key evicts oldest without blocking the new IP.
    base_clock[0] += 1.0
    assert bounded.record_failure("203.0.113.99") == 0
    assert bounded.tracked_key_count() == 1024
    assert bounded.check("203.0.113.99") == 0


def test_pm_web_auth_init_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    import getpass
    from scripts import pm as pm_cli

    state_dir = tmp_path / "cli-web-state"
    data_dir = tmp_path / "cli-data-dir"
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    monkeypatch.delenv("PORTFOLIO_CONFIG_FILE", raising=False)

    # Mismatch rejected
    prompts = iter(["alpha-1", "alpha-2"])
    monkeypatch.setattr(getpass, "getpass", lambda _prompt="": next(prompts))
    rc = pm_cli.main(["web", "auth", "init", "--username", "admin", "--state-dir", str(state_dir), "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["success"] is False

    # Valid init succeeds and does not print password
    secret = "cli-secret-98765"
    prompts2 = iter([secret, secret])
    monkeypatch.setattr(getpass, "getpass", lambda _prompt="": next(prompts2))
    rc2 = pm_cli.main(["web", "auth", "init", "--username", "admin", "--state-dir", str(state_dir), "--json"])
    assert rc2 == 0
    raw_out = capsys.readouterr().out
    assert secret not in raw_out
    payload = json.loads(raw_out)
    assert payload["success"] is True
    assert payload["username"] == "admin"

    store = AuthStore(database_path(state_dir))
    assert store.login("admin", secret) is not None

    # Re-init refuses overwrite
    prompts3 = iter(["new-secret", "new-secret"])
    monkeypatch.setattr(getpass, "getpass", lambda _prompt="": next(prompts3))
    rc3 = pm_cli.main(["web", "auth", "init", "--username", "admin", "--state-dir", str(state_dir), "--json"])
    assert rc3 == 1
