"""Offline tests for src/web/network.py and src/web/config.py."""
from __future__ import annotations

from pathlib import Path

import pytest
from starlette.datastructures import Headers

from src.web.config import (
    DEFAULT_ALLOWED_CIDRS,
    DEFAULT_LISTEN_HOST,
    DEFAULT_PORT,
    DEFAULT_SESSION_TTL_SECONDS,
    load_web_settings,
)
from src.web.network import NetworkPolicy, address


def test_address_unwraps_ipv4_mapped_and_rejects_scope_or_hostnames():
    assert str(address("127.0.0.1")) == "127.0.0.1"
    assert str(address("::1")) == "::1"
    assert str(address("::ffff:127.0.0.1")) == "127.0.0.1"
    assert str(address("::ffff:192.0.2.5")) == "192.0.2.5"

    for bad in ("localhost", "example.com", "fe80::1%en0", "127.0.0.1%eth0", "", None, 123):
        with pytest.raises(ValueError):
            address(bad)


def test_network_policy_cidr_admission_and_empty_deny_all():
    policy = NetworkPolicy("127.0.0.1", ["127.0.0.1/32", "::1/128"])
    assert policy.loopback_only is True
    assert policy.permits_peer("127.0.0.1") is True
    assert policy.permits_peer("::1") is True
    assert policy.permits_peer("::ffff:127.0.0.1") is True
    assert policy.permits_peer("198.51.100.1") is False
    assert policy.permits_peer("fe80::1%en0") is False
    assert policy.permits_peer("not-an-ip") is False

    # Empty allowed_cidrs is valid and denies every peer including loopback.
    deny_all = NetworkPolicy("127.0.0.1", [])
    assert deny_all.permits_peer("127.0.0.1") is False
    assert deny_all.permits_peer("::1") is False

    # Custom CIDR range
    custom = NetworkPolicy("198.51.100.10", ["198.51.100.0/24"])
    assert custom.loopback_only is False
    assert custom.permits_peer("198.51.100.42") is True
    assert custom.permits_peer("::ffff:198.51.100.42") is True
    assert custom.permits_peer("127.0.0.1") is False

    # Fail-closed CIDR validation
    for bad_cidrs in ("127.0.0.1/32", ["127.0.0.1"], ["127.0.0.5/24"], ["fe80::/64%en0"], [123]):
        with pytest.raises(ValueError):
            NetworkPolicy("127.0.0.1", bad_cidrs)  # type: ignore[arg-type]


def test_network_policy_origin_validation():
    policy = NetworkPolicy("127.0.0.1", ["127.0.0.1/32", "::1/128"])

    # Exact numeric IPv4 match
    scope_v4 = {"scheme": "http", "server": ("127.0.0.1", 8767)}
    assert policy.origin(scope_v4, Headers({"host": "127.0.0.1:8767"}), 8767) == "http://127.0.0.1:8767"
    assert policy.origin(scope_v4, Headers({"host": "localhost:8767"}), 8767) == "http://localhost:8767"
    assert policy.origin(scope_v4, Headers({"host": "LOCALHOST:8767"}), 8767) == "http://LOCALHOST:8767"

    # IPv6 bracket match
    scope_v6 = {"scheme": "https", "server": ("::1", 8767)}
    assert policy.origin(scope_v6, Headers({"host": "[::1]:8767"}), 8767) == "https://[::1]:8767"
    assert policy.origin(scope_v6, Headers({"host": "localhost:8767"}), 8767) == "https://localhost:8767"

    # Non-loopback destination rejects localhost and arbitrary domains / MagicDNS
    scope_remote = {"scheme": "http", "server": ("198.51.100.10", 8767)}
    assert policy.origin(scope_remote, Headers({"host": "198.51.100.10:8767"}), 8767) == "http://198.51.100.10:8767"
    assert policy.origin(scope_remote, Headers({"host": "localhost:8767"}), 8767) is None
    assert policy.origin(scope_remote, Headers({"host": "myhost.ts.net:8767"}), 8767) is None
    assert policy.origin(scope_remote, Headers({"host": "198.51.100.11:8767"}), 8767) is None

    # Duplicate Host headers rejected
    dup_headers = Headers(raw=[(b"host", b"127.0.0.1:8767"), (b"host", b"127.0.0.1:8767")])
    assert policy.origin(scope_v4, dup_headers, 8767) is None

    # Missing Host, wrong port, unspecified server, wrong scheme, bracketed IPv4 rejected
    assert policy.origin(scope_v4, Headers({}), 8767) is None
    assert policy.origin(scope_v4, Headers({"host": "127.0.0.1:8765"}), 8767) is None
    assert policy.origin(scope_v4, Headers({"host": "127.0.0.1"}), 8767) is None
    assert policy.origin({"scheme": "http", "server": ("0.0.0.0", 8767)}, Headers({"host": "0.0.0.0:8767"}), 8767) is None
    assert policy.origin({"scheme": "ws", "server": ("127.0.0.1", 8767)}, Headers({"host": "127.0.0.1:8767"}), 8767) is None
    assert policy.origin(scope_v4, Headers({"host": "[127.0.0.1]:8767"}), 8767) is None
    assert policy.origin({"scheme": "http", "server": None}, Headers({"host": "127.0.0.1:8767"}), 8767) is None


def test_load_web_settings_defaults_and_overrides(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")

    settings = load_web_settings(cfg, environ={}, repo_root=tmp_path)
    assert settings.network.listen_host == DEFAULT_LISTEN_HOST
    assert settings.port == DEFAULT_PORT
    assert tuple(str(n) for n in settings.network.allowed) == DEFAULT_ALLOWED_CIDRS
    assert settings.session_ttl_seconds == DEFAULT_SESSION_TTL_SECONDS
    assert settings.visible_accounts == ()
    assert settings.default_account == ""

    # YAML + env overrides
    state_dir = tmp_path / "custom-web-state"
    data_dir = tmp_path / "business-data"
    cfg.write_text(
        f"""
data:
  dir: "{data_dir}"
web:
  listen_host: "127.0.0.1"
  port: 8769
  allowed_cidrs:
    - "127.0.0.1/32"
  state_dir: "{state_dir}"
  visible_accounts:
    - "acct_a"
    - "acct_b"
  default_account: "acct_b"
  login_rate_limit:
    window_seconds: 600
    max_failures: 5
    cooldown_seconds: 120
""",
        encoding="utf-8",
    )
    loaded = load_web_settings(
        cfg,
        environ={"PM_WEB_PORT": "8770", "PM_WEB_ALLOWED_CIDRS": ""},
        repo_root=tmp_path,
    )
    assert loaded.port == 8770
    assert loaded.network.allowed == ()
    assert loaded.state_dir == state_dir
    assert loaded.visible_accounts == ("acct_a", "acct_b")
    assert loaded.default_account == "acct_b"
    assert loaded.rate_limit.max_failures == 5
    assert loaded.rate_limit.cooldown_seconds == 120


def test_load_web_settings_fail_closed_validation(tmp_path: Path):
    data_dir = tmp_path / "data"

    # 1. state_dir inside data_dir rejected
    cfg_inside = tmp_path / "inside.yaml"
    cfg_inside.write_text(
        f'data:\n  dir: "{data_dir}"\nweb:\n  state_dir: "{data_dir / "web"}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="state_dir"):
        load_web_settings(cfg_inside, environ={}, repo_root=tmp_path)

    # 2. state_dir equal to data_dir rejected
    cfg_eq = tmp_path / "eq.yaml"
    cfg_eq.write_text(
        f'data:\n  dir: "{data_dir}"\nweb:\n  state_dir: "{data_dir}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="state_dir"):
        load_web_settings(cfg_eq, environ={}, repo_root=tmp_path)

    # 3. Hostname listen_host rejected
    cfg_host = tmp_path / "host.yaml"
    cfg_host.write_text('web:\n  listen_host: "localhost"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_web_settings(cfg_host, environ={}, repo_root=tmp_path)

    # 4. Flat dotted key rejected
    cfg_dot = tmp_path / "dot.yaml"
    cfg_dot.write_text('web:\n  "login_rate_limit.max_failures": 5\n', encoding="utf-8")
    with pytest.raises(ValueError, match="点号"):
        load_web_settings(cfg_dot, environ={}, repo_root=tmp_path)

    # 5. Secret key inside web rejected
    cfg_secret = tmp_path / "secret.yaml"
    cfg_secret.write_text('web:\n  password: "nope"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="凭据"):
        load_web_settings(cfg_secret, environ={}, repo_root=tmp_path)

    # 6. default_account not in visible_accounts rejected
    cfg_acct = tmp_path / "acct.yaml"
    cfg_acct.write_text(
        'web:\n  visible_accounts: ["acct_a"]\n  default_account: "acct_b"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="default_account"):
        load_web_settings(cfg_acct, environ={}, repo_root=tmp_path)

    # 7. Bool port rejected
    cfg_bool = tmp_path / "bool.yaml"
    cfg_bool.write_text("web:\n  port: true\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_web_settings(cfg_bool, environ={}, repo_root=tmp_path)
