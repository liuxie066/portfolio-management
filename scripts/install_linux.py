#!/usr/bin/env python3
"""Install Linux deployment assets for scheduled portfolio NAV jobs.

The script is intentionally conservative:
- default mode is dry-run;
- it requires and never overwrites an explicitly prepared config.yaml;
- it only enables timers or the loopback API when explicitly requested.
"""
from __future__ import annotations

import argparse
import getpass
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.configuration.feishu_credentials import (  # noqa: E402
    AGENT_APP_SECRET_CREDENTIAL,
    LISTENER_APP_SECRET_CREDENTIAL,
    LYNX_API_READ_SECONDARY_TOKEN_CREDENTIAL,
    LYNX_API_READ_TOKEN_CREDENTIAL,
    LYNX_API_SECONDARY_TOKEN_CREDENTIAL,
    LYNX_API_TOKEN_CREDENTIAL,
)
from src.maintenance.service_units import (  # noqa: E402
    API_SERVICE_NAME,
    CASH_FLOW_SERVICE_NAME,
    CASH_FLOW_TIMER_NAME,
    EVENING_SERVICE_NAME,
    EVENING_TIMER_NAME,
    FEISHU_PREFLIGHT_SERVICE_NAME,
    HOLDINGS_EVENT_SERVICE_NAME,
    QUALITY_LOCK_FILE,
    QUALITY_SERVICE_NAME,
    QUALITY_TIMER_NAME,
    RECEIPT_LOCK_FILE,
    RECEIPT_SERVICE_NAME,
    RECEIPT_TIMER_NAME,
    SCHEDULE_LOCK_FILE,
    SERVICE_NAME,
    SQLITE_BACKUP_LOCK_FILE,
    SQLITE_BACKUP_SERVICE_NAME,
    SQLITE_BACKUP_TIMER_NAME,
    TIMER_NAME,
)

# Keep in sync with src/storage/sqlite/backup.py::ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS
# and src/config.py::{normalize_storage_backend,parse_strict_bool} without pulling
# third-party runtime dependencies (such as pydantic) at installer import time.
ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS = 270.0
_STRICT_TRUE_VALUES = frozenset({"1", "true", "yes", "y", "on"})
_STRICT_FALSE_VALUES = frozenset({"0", "false", "no", "n", "off"})


def normalize_storage_backend(raw: object) -> str:
    """Validate and normalize an explicit storage.backend value ('feishu' or 'sqlite')."""
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"unsupported storage.backend: {raw!r}")
    normalized = str(raw).strip().lower()
    if normalized not in {"feishu", "sqlite"}:
        raise ValueError(f"unsupported storage.backend: {raw!r}")
    return normalized


def parse_strict_bool(
    raw: object,
    *,
    key: str = "notifications.feishu.enabled",
) -> bool:
    """Parse an explicit boolean setting strictly; reject typos and unsupported types."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized in _STRICT_TRUE_VALUES:
            return True
        if normalized in _STRICT_FALSE_VALUES:
            return False
    raise ValueError(
        f"invalid boolean value for {key}: {raw!r} "
        "(expected true/false/1/0/yes/no/on/off)"
    )

DEFAULT_MORNING_ON_CALENDAR = "Mon..Sat *-*-* 08:10:00 Asia/Shanghai"
DEFAULT_EVENING_ON_CALENDAR = "Mon..Fri *-*-* 17:10:00 Asia/Shanghai"
DEFAULT_QUALITY_REFRESH_INTERVAL = "15min"
DEFAULT_RECEIPT_DISPATCH_INTERVAL = "5min"
DEFAULT_CASH_FLOW_ON_CALENDAR = "*-*-* *:00/15:00 Asia/Shanghai"
DEFAULT_SQLITE_BACKUP_ON_CALENDAR = "*-*-* 03:30:00 Asia/Shanghai"
DEFAULT_SQLITE_BACKUP_TIMEOUT = 30
DEFAULT_OPTIONS_MONITOR_ENV_FILE = "/etc/options-monitor/options-monitor.env"
ENCRYPTED_CREDENTIAL_STORE_DIR = Path("/etc/credstore.encrypted")
FEISHU_CREDENTIAL_NAMES = (
    AGENT_APP_SECRET_CREDENTIAL,
    LISTENER_APP_SECRET_CREDENTIAL,
)
LYNX_CREDENTIAL_NAMES = (
    LYNX_API_TOKEN_CREDENTIAL,
    LYNX_API_SECONDARY_TOKEN_CREDENTIAL,
    LYNX_API_READ_TOKEN_CREDENTIAL,
    LYNX_API_READ_SECONDARY_TOKEN_CREDENTIAL,
)
PLAINTEXT_LYNX_SECRET_ENV_KEYS = frozenset(
    {
        "PM_LYNX_API_TOKEN",
        "PM_LYNX_API_SECONDARY_TOKEN",
        "PM_LYNX_API_READ_TOKEN",
        "PM_LYNX_API_READ_SECONDARY_TOKEN",
    }
)
LYNX_YAML_SECRET_KEYS = frozenset(
    {
        "token",
        "secondary_token",
        "read_token",
        "read_secondary_token",
        "tokens",
        "read_tokens",
    }
)
TARGET_ENV_DEPLOYMENT_OVERRIDE_KEYS = frozenset(
    {
        "PORTFOLIO_CONFIG_FILE",
        "PM_STORAGE_BACKEND",
        "PM_FEISHU_NOTIFICATIONS_ENABLED",
        "PM_LYNX_API_ENABLED",
        "PM_BACKUP_ONLINE_QUIESCE_ENABLED",
        "PM_BACKUP_QUIESCE_MODE",
        "PM_BACKUP_TIMEOUT",
    }
)
LEGACY_FEISHU_ROLE_ENV_KEYS = frozenset(
    {
        "FEISHU_BITABLE_APP_ID",
        "FEISHU_BITABLE_APP_SECRET",
        "FEISHU_CONVERSATION_APP_ID",
        "FEISHU_CONVERSATION_APP_SECRET",
        "FEISHU_CONVERSATION_OPEN_ID",
        "FEISHU_RECEIPT_APP_ID",
        "FEISHU_RECEIPT_APP_SECRET",
        "FEISHU_RECEIPT_OPEN_ID",
        "OM_FEISHU_BOT_APP_ID",
        "OM_FEISHU_BOT_APP_SECRET",
        "OM_FEISHU_BOT_USER_OPEN_ID",
    }
)
OPTIONS_MONITOR_FEISHU_KEYS = (
    "OM_FEISHU_BOT_APP_ID",
    "OM_FEISHU_BOT_APP_SECRET",
    "OM_FEISHU_BOT_USER_OPEN_ID",
)
PLAINTEXT_FEISHU_SECRET_ENV_KEYS = frozenset(
    {
        "FEISHU_APP_SECRET",
        "FEISHU_AGENT_APP_SECRET",
        "FEISHU_LISTENER_APP_SECRET",
        "FEISHU_BITABLE_APP_SECRET",
        "FEISHU_CONVERSATION_APP_SECRET",
        "FEISHU_RECEIPT_APP_SECRET",
        "OM_FEISHU_BOT_APP_SECRET",
    }
)
CANONICAL_FEISHU_NONSECRET_ENV_KEYS = {
    "FEISHU_AGENT_APP_ID": "feishu.agent.app_id",
    "FEISHU_AGENT_OPEN_ID": "feishu.agent.open_id",
    "FEISHU_LISTENER_APP_ID": "feishu.listener.app_id",
}
YAML_APP_SECRET_KEY_PATTERN = re.compile(
    r"(?:^|[\s{,\-])(?:app_secret|'app_secret'|\"app_secret\")\s*:"
)


@dataclass(frozen=True)
class InstallPaths:
    app_dir: Path
    config_dir: Path
    config_file: Path
    env_file: Path
    data_dir: Path
    reports_dir: Path
    systemd_dir: Path
    python_bin: Path
    launcher_path: Path


def _default_user() -> str:
    return os.environ.get("SUDO_USER") or getpass.getuser()


def _as_path(value: str | Path) -> Path:
    return Path(value).expanduser()


def build_paths(args) -> InstallPaths:
    app_dir = _as_path(args.app_dir)
    config_dir = _as_path(args.config_dir)
    data_dir = _as_path(args.data_dir)
    reports_dir = _as_path(args.reports_dir)
    systemd_dir = _as_path(args.systemd_dir)
    config_file = _as_path(args.config_file) if args.config_file else config_dir / "config.yaml"
    env_file = _as_path(args.env_file) if args.env_file else config_dir / "portfolio-management.env"
    python_bin = _as_path(args.python) if args.python else app_dir / ".venv" / "bin" / "python"
    launcher_path = _as_path(args.launcher)
    return InstallPaths(
        app_dir=app_dir,
        config_dir=config_dir,
        config_file=config_file,
        env_file=env_file,
        data_dir=data_dir,
        reports_dir=reports_dir,
        systemd_dir=systemd_dir,
        python_bin=python_bin,
        launcher_path=launcher_path,
    )


def render_config_yaml(paths: InstallPaths) -> str:
    """Render a deploy-ready config skeleton without real secrets."""
    payload = {
        "account": "lx",
        "initial_value": 0,
        "start_year": 2024,
        "data": {"dir": str(paths.data_dir)},
        "storage": {
            "backend": "feishu",
            "sqlite": {"path": ""},
        },
        "notifications": {
            "feishu": {"enabled": True},
        },
        "nav": {"disable_runtime_validation": False},
        "service": {
            "host": "127.0.0.1",
            "port": 8765,
            "url": "",
            "backup_quiesce": {"enabled": False},
            "lynx_api": {
                "enabled": False,
                "bind_host": "",
                "bind_port": 8766,
                "allowed_cidrs": [
                    "127.0.0.1/32",
                    "::1/128",
                    "100.64.0.0/10",
                ],
            },
        },
        "quality": {
            "read_token": "",
            "instance_id": "portfolio-management-prod",
            "accounts": ["lx", "sy"],
            "onboarded": False,
        },
        "report": {
            "account_label": "lx",
            "reports_dir": str(paths.reports_dir),
            "publish_root": str(paths.reports_dir / "public"),
            "sync_futu_cash_mmf": False,
            "sync_futu_dry_run": True,
            "disable_nav_runtime_validation": False,
        },
        "futu": {
            "profiles": {
                "lx": {
                    "host": "127.0.0.1",
                    "port": 11111,
                    "acc_id": None,
                    "trd_env": "REAL",
                    "trd_market": "HK",
                },
                "sy": {
                    "host": "127.0.0.1",
                    "port": 11112,
                    "acc_id": None,
                    "trd_env": "REAL",
                    "trd_market": "HK",
                },
            },
        },
        "cash_flow": {
            "effects": {
                "cutover_date": None,
                "db_path": str(paths.data_dir / "cash_flow_effects.sqlite3"),
            },
        },
        "finnhub_api_key": "",
        "feishu": {
            "agent": {"app_id": "", "open_id": ""},
            "listener": {"app_id": ""},
            "app_token": "",
            "tables": {
                "holdings": "",
                "transactions": "",
                "nav_history": "",
                "cash_flow": "",
                "holdings_snapshot": "",
                "compensation_tasks": "",
                "schema_version": "",
            },
        },
    }
    header = (
        "# portfolio-management production config.\n"
        "# Feishu App Secrets are delivered only through systemd credentials.\n"
        "# Fill non-secret Feishu routing plus Futu/API settings before enablement.\n\n"
    )
    return header + yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


def _env_assignments(content: str, *, label: str) -> dict[str, int]:
    positions: dict[str, int] = {}
    for index, line in enumerate(content.splitlines(keepends=True)):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if not key:
            continue
        if key in positions:
            raise ValueError(f"duplicate {label} env key: {key}")
        positions[key] = index
    return positions


def detect_legacy_feishu_role_env_keys(
    path: str | Path,
    *,
    location: str,
) -> list[dict[str, str]]:
    """Report legacy role key names without retaining or returning values."""
    source = _as_path(path)
    if not source.exists():
        return []

    detected = []
    positions: set[str] = set()
    with source.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key = stripped.split("=", 1)[0].strip()
            if key in positions:
                label = (
                    "options-monitor"
                    if location == "options_monitor_env"
                    else "target"
                    if location == "target_env"
                    else location
                )
                raise ValueError(f"duplicate {label} env key: {key}")
            positions.add(key)
            if key in LEGACY_FEISHU_ROLE_ENV_KEYS:
                detected.append({"location": location, "key": key})
    return sorted(detected, key=lambda item: item["key"])


def _env_secret_key_presence(path: Path, *, location: str) -> list[dict[str, str]]:
    if not path.exists():
        return []
    detected = []
    with path.open("r", encoding="utf-8") as source:
        for line in source:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key = stripped.split("=", 1)[0].strip()
            if key in PLAINTEXT_FEISHU_SECRET_ENV_KEYS:
                detected.append({"location": location, "key": key})
    return detected


def _yaml_secret_key_presence(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as source:
        for line in source:
            stripped = line.lstrip()
            if not stripped or stripped.startswith("#") or ":" not in stripped:
                continue
            if YAML_APP_SECRET_KEY_PATTERN.search(stripped):
                return [{"location": "config_file", "key": "app_secret"}]
    return []


def _unquote_env_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _yaml_lynx_plaintext_token_presence(path: Path) -> list[dict[str, str]]:
    """Detect any Lynx bearer token keys in config.yaml (including empty placeholders) without reading values."""
    if not path.exists():
        return []
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(payload, dict):
        return []
    found: set[str] = set()
    service = payload.get("service")
    if isinstance(service, dict):
        lynx_api = service.get("lynx_api")
        if isinstance(lynx_api, dict):
            for key in lynx_api:
                if str(key).lower() in LYNX_YAML_SECRET_KEYS:
                    found.add(f"service.lynx_api.{key}")
        for key in service:
            key_text = str(key)
            if key_text.lower().startswith("lynx_api."):
                leaf = key_text.rsplit(".", 1)[-1].lower()
                if leaf in LYNX_YAML_SECRET_KEYS:
                    found.add(f"service.{key_text}")
    flat_lynx_api = payload.get("service.lynx_api")
    if isinstance(flat_lynx_api, dict):
        for key in flat_lynx_api:
            if str(key).lower() in LYNX_YAML_SECRET_KEYS:
                found.add(f"service.lynx_api.{key}")
    for key in payload:
        key_text = str(key)
        if key_text.lower().startswith("service.lynx_api."):
            leaf = key_text.rsplit(".", 1)[-1].lower()
            if leaf in LYNX_YAML_SECRET_KEYS:
                found.add(key_text)
    return [{"location": "config_file", "key": item} for item in sorted(found)]


def _env_lynx_secret_key_presence(path: Path, *, location: str) -> list[dict[str, str]]:
    if not path.exists():
        return []
    detected = []
    with path.open("r", encoding="utf-8") as source:
        for line in source:
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")) or "=" not in stripped:
                continue
            key = stripped.split("=", 1)[0].strip()
            if key in PLAINTEXT_LYNX_SECRET_ENV_KEYS:
                detected.append({"location": location, "key": key})
    return detected


def detect_plaintext_lynx_shadows(paths: InstallPaths) -> list[dict[str, str]]:
    findings = [
        *_env_lynx_secret_key_presence(paths.env_file, location="target_env"),
        *_yaml_lynx_plaintext_token_presence(paths.config_file),
    ]
    return sorted(findings, key=lambda item: (item["location"], item["key"]))


def _read_target_env_deployment_overrides(path: str | Path | None) -> dict[str, str]:
    """Read only non-secret deployment override flags from the target env file."""
    if path is None:
        return {}
    source = _as_path(path)
    if not source.is_file():
        return {}
    overrides: dict[str, str] = {}
    seen: set[str] = set()
    with source.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")) or "=" not in stripped:
                continue
            key, raw_value = stripped.split("=", 1)
            key = key.strip()
            if not key:
                continue
            if key in seen:
                raise ValueError(f"duplicate target env key: {key}")
            seen.add(key)
            if key in TARGET_ENV_DEPLOYMENT_OVERRIDE_KEYS:
                overrides[key] = _unquote_env_value(raw_value)
    return overrides


DEPLOYMENT_SWITCH_YAML_PATHS = (
    ("storage", "backend"),
    ("notifications", "feishu", "enabled"),
    ("service", "lynx_api", "enabled"),
    ("service", "backup_quiesce", "enabled"),
)
SYSTEMD_CALENDAR_SHORTHANDS = frozenset(
    {
        "minutely",
        "hourly",
        "daily",
        "monthly",
        "weekly",
        "yearly",
        "quarterly",
        "semiannually",
    }
)
SYSTEMD_WEEKDAY_NAMES = frozenset(
    {
        "mon",
        "tue",
        "wed",
        "thu",
        "fri",
        "sat",
        "sun",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    }
)
SYSTEMD_TIMESPAN_UNITS = frozenset(
    {
        "usec",
        "us",
        "μs",
        "msec",
        "ms",
        "seconds",
        "second",
        "sec",
        "s",
        "minutes",
        "minute",
        "min",
        "m",
        "hours",
        "hour",
        "hr",
        "h",
        "days",
        "day",
        "d",
        "weeks",
        "week",
        "w",
        "months",
        "month",
        "M",
        "years",
        "year",
        "y",
    }
)


def _absolute_config_file(path: Path) -> Path:
    """Return an absolute config path without dereferencing symlinks."""
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _format_systemd_env_line(key: str, value: str) -> str:
    if any(ch.isspace() for ch in value) or '"' in value or "\\" in value:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'Environment="{key}={escaped}"'
    return f"Environment={key}={value}"


def _yaml_nested_value(payload: dict[str, object], *parts: str) -> object:
    """Read a nested YAML mapping value using the exact lookup semantics of src.config."""
    node: object = payload
    for part in parts:
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None
    return node


def _detect_ambiguous_dotted_deployment_keys(
    payload: dict[str, object],
    paths: Iterable[tuple[str, ...]] = DEPLOYMENT_SWITCH_YAML_PATHS,
) -> list[str]:
    """Detect dotted YAML keys that src.config ignores at runtime."""
    found: set[str] = set()
    for parts in paths:
        for prefix_len in range(len(parts)):
            node: object = payload
            for part in parts[:prefix_len]:
                if isinstance(node, dict) and part in node:
                    node = node[part]
                else:
                    node = None
                    break
            if not isinstance(node, dict):
                continue
            for end in range(prefix_len + 2, len(parts) + 1):
                dotted = ".".join(parts[prefix_len:end])
                if dotted in node:
                    found.add(".".join(parts))
                    break
    return sorted(found)


def _validate_target_env_config_path(
    config_file: Path,
    env_overrides: dict[str, str],
    *,
    app_dir: Path | None = None,
) -> None:
    """Fail closed if target EnvironmentFile redirects PORTFOLIO_CONFIG_FILE to a different YAML."""
    if "PORTFOLIO_CONFIG_FILE" not in env_overrides:
        return
    raw_env_config = env_overrides["PORTFOLIO_CONFIG_FILE"]
    if not raw_env_config.strip():
        raise RuntimeError(
            "target_env:PORTFOLIO_CONFIG_FILE conflicts with configured --config-file"
        )
    env_config_path = Path(raw_env_config).expanduser()
    if not env_config_path.is_absolute():
        base_dir = app_dir if app_dir is not None else Path.cwd()
        resolved_env_config = (base_dir / env_config_path).resolve()
    else:
        resolved_env_config = env_config_path.resolve()
    resolved_config = config_file.resolve()
    if resolved_env_config != resolved_config:
        raise RuntimeError(
            "target_env:PORTFOLIO_CONFIG_FILE conflicts with configured --config-file; "
            "align target EnvironmentFile or pass matching --config-file"
        )


def _read_config_deployment_profile(
    config_file: str | Path,
    *,
    env_file: str | Path | None = None,
    app_dir: str | Path | None = None,
) -> dict[str, object]:
    """Read effective non-secret storage/notification/Lynx flags (target env > config.yaml > defaults)."""
    path = _as_path(config_file)
    resolved_app_dir = _as_path(app_dir) if app_dir is not None else None
    env_overrides = _read_target_env_deployment_overrides(env_file)
    _validate_target_env_config_path(path, env_overrides, app_dir=resolved_app_dir)

    payload: dict[str, object] = {}
    if path.is_file():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            loaded = {}
        if isinstance(loaded, dict):
            payload = loaded

    ambiguous_dotted = _detect_ambiguous_dotted_deployment_keys(payload)
    if ambiguous_dotted:
        raise RuntimeError(
            "unsupported dotted YAML key(s) ignored at runtime: "
            + ", ".join(ambiguous_dotted)
            + "; rewrite using nested YAML mappings"
        )

    env_backend = env_overrides.get("PM_STORAGE_BACKEND")
    raw_backend = (
        env_backend
        if env_backend is not None and env_backend != ""
        else _yaml_nested_value(payload, "storage", "backend")
    )
    if raw_backend is None or raw_backend == "":
        backend = "feishu"
    else:
        try:
            backend = normalize_storage_backend(raw_backend)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None

    env_notif = env_overrides.get("PM_FEISHU_NOTIFICATIONS_ENABLED")
    raw_notif = (
        env_notif
        if env_notif is not None and env_notif != ""
        else _yaml_nested_value(payload, "notifications", "feishu", "enabled")
    )
    if raw_notif is None or raw_notif == "":
        feishu_notifications_enabled = backend == "feishu"
    else:
        try:
            feishu_notifications_enabled = parse_strict_bool(
                raw_notif,
                key="notifications.feishu.enabled",
            )
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None

    env_lynx = env_overrides.get("PM_LYNX_API_ENABLED")
    raw_lynx = (
        env_lynx
        if env_lynx is not None and env_lynx != ""
        else _yaml_nested_value(payload, "service", "lynx_api", "enabled")
    )
    if raw_lynx is None or raw_lynx == "":
        lynx_api_enabled = False
    else:
        try:
            lynx_api_enabled = parse_strict_bool(
                raw_lynx,
                key="service.lynx_api.enabled",
            )
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None

    env_quiesce = env_overrides.get("PM_BACKUP_ONLINE_QUIESCE_ENABLED")
    raw_quiesce = (
        env_quiesce
        if env_quiesce is not None and env_quiesce != ""
        else _yaml_nested_value(payload, "service", "backup_quiesce", "enabled")
    )
    if raw_quiesce is None or raw_quiesce == "":
        backup_quiesce_enabled = False
    else:
        try:
            backup_quiesce_enabled = parse_strict_bool(
                raw_quiesce,
                key="service.backup_quiesce.enabled",
            )
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None

    backup_quiesce_mode_override: str | None = None
    if "PM_BACKUP_QUIESCE_MODE" in env_overrides:
        raw_mode = env_overrides["PM_BACKUP_QUIESCE_MODE"]
        if raw_mode not in {"online", "maintenance"}:
            raise RuntimeError(
                "unsupported target_env:PM_BACKUP_QUIESCE_MODE; "
                "expected exact 'online' or 'maintenance'"
            )
        backup_quiesce_mode_override = raw_mode

    backup_timeout_override: float | None = None
    if "PM_BACKUP_TIMEOUT" in env_overrides:
        raw_env_timeout = env_overrides["PM_BACKUP_TIMEOUT"]
        if not raw_env_timeout or raw_env_timeout != raw_env_timeout.strip():
            raise RuntimeError(
                "invalid target_env:PM_BACKUP_TIMEOUT; must be a finite non-negative number"
            )
        try:
            parsed_env_timeout = float(raw_env_timeout)
        except ValueError:
            raise RuntimeError(
                "invalid target_env:PM_BACKUP_TIMEOUT; must be a finite non-negative number"
            ) from None
        if not math.isfinite(parsed_env_timeout) or parsed_env_timeout < 0:
            raise RuntimeError(
                "invalid target_env:PM_BACKUP_TIMEOUT; must be a finite non-negative number"
            )
        backup_timeout_override = parsed_env_timeout

    return {
        "storage_backend": backend,
        "feishu_notifications_enabled": feishu_notifications_enabled,
        "lynx_api_enabled": lynx_api_enabled,
        "backup_quiesce_enabled": backup_quiesce_enabled,
        "backup_quiesce_mode_override": backup_quiesce_mode_override,
        "backup_timeout_override": backup_timeout_override,
    }


def detect_plaintext_feishu_shadows(
    paths: InstallPaths,
    *,
    options_monitor_env_file: str | Path,
) -> list[dict[str, str]]:
    """Report legacy secret key names without retaining or returning values."""

    findings = [
        *_env_secret_key_presence(
            _as_path(options_monitor_env_file),
            location="options_monitor_env",
        ),
        *_env_secret_key_presence(paths.env_file, location="target_env"),
        *_yaml_secret_key_presence(paths.config_file),
    ]
    return sorted(findings, key=lambda item: (item["location"], item["key"]))


def _canonical_nonsecret_env_mapping(path: str | Path) -> dict[str, str]:
    source = _as_path(path)
    if not source.exists():
        return {}
    selected = {}
    with source.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key = stripped.split("=", 1)[0].strip()
            logical_key = CANONICAL_FEISHU_NONSECRET_ENV_KEYS.get(key)
            if logical_key is None:
                continue
            value = stripped.split("=", 1)[1].strip().strip("'\"")
            if value:
                selected[logical_key] = value
    return selected


def verify_feishu_role_mapping(
    config_file: str | Path,
    *,
    env_file: str | Path | None = None,
    storage_backend: str = "feishu",
    feishu_notifications_enabled: bool = True,
) -> dict[str, object]:
    """Require explicit canonical non-secret roles before deployment writes."""

    path = _as_path(config_file)
    if not path.is_file():
        raise RuntimeError(
            "Feishu role mapping not verified: create config.yaml with explicit "
            "feishu.agent and feishu.listener mappings before --apply"
        )
    if _yaml_secret_key_presence(path):
        raise RuntimeError(
            "Feishu role mapping not verified: plaintext app_secret in config.yaml"
        )
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        raise RuntimeError(
            "Feishu role mapping not verified: invalid config.yaml"
        ) from None
    feishu = payload.get("feishu") if isinstance(payload, dict) else None
    agent = feishu.get("agent") if isinstance(feishu, dict) else None
    listener = feishu.get("listener") if isinstance(feishu, dict) else None
    all_configured = {
        "feishu.agent.app_id": (
            agent.get("app_id") if isinstance(agent, dict) else None
        ),
        "feishu.agent.open_id": (
            agent.get("open_id") if isinstance(agent, dict) else None
        ),
        "feishu.listener.app_id": (
            listener.get("app_id") if isinstance(listener, dict) else None
        ),
    }
    if storage_backend == "sqlite":
        if feishu_notifications_enabled:
            required_keys = ["feishu.agent.app_id", "feishu.agent.open_id"]
        else:
            required_keys = []
    else:
        required_keys = list(all_configured)
    configured = {key: all_configured[key] for key in required_keys}
    env_mapping = (
        _canonical_nonsecret_env_mapping(env_file) if env_file is not None else {}
    )
    conflicts = [
        key
        for key, config_value in configured.items()
        if isinstance(config_value, str)
        and config_value.strip()
        and key in env_mapping
        and config_value.strip() != env_mapping[key]
    ]
    if conflicts:
        raise RuntimeError(
            "Feishu role mapping not verified: conflicting canonical key(s): "
            + ", ".join(conflicts)
        )
    resolved = {
        key: (
            value.strip()
            if isinstance(value, str) and value.strip()
            else env_mapping.get(key)
        )
        for key, value in configured.items()
    }
    missing = [
        key
        for key, value in resolved.items()
        if not isinstance(value, str) or not value.strip()
    ]
    if missing:
        raise RuntimeError(
            "Feishu role mapping not verified: missing canonical key(s): "
            + ", ".join(missing)
        )
    legacy_roles = [
        f"feishu.{role}"
        for role in ("bitable", "conversation", "receipt")
        if isinstance(feishu, dict) and role in feishu
    ]
    return {
        "verified": True,
        "required_keys": list(configured),
        "sources": {
            key: "target_env" if key in env_mapping else "config_file"
            for key in configured
        },
        "legacy_role_keys_detected": legacy_roles,
        "secret_values_read": False,
    }


def render_env_file(
    paths: InstallPaths,
    *,
    existing_content: str | None = None,
) -> str:
    if existing_content is None:
        config_file_abs = _absolute_config_file(paths.config_file)
        existing_content = "\n".join([
            f"PORTFOLIO_CONFIG_FILE={config_file_abs}",
            f"PM_DATA_DIR={paths.data_dir}",
            f"PM_REPORTS_DIR={paths.reports_dir}",
            f"PORTFOLIO_PM_BIN={paths.launcher_path}",
            "PM_QUALITY_READ_TOKEN=",
            "PYTHONUNBUFFERED=1",
            "",
        ])

    _env_assignments(existing_content, label="target")
    return existing_content


def render_launcher(paths: InstallPaths) -> str:
    config_file_abs = _absolute_config_file(paths.config_file)
    return f"""#!/usr/bin/env bash
set -euo pipefail

unset PYTHONHOME
export PYTHONPATH="{paths.app_dir}"
export PORTFOLIO_CONFIG_FILE="${{PORTFOLIO_CONFIG_FILE:-{config_file_abs}}}"
exec "{paths.python_bin}" "{paths.app_dir / "scripts" / "pm.py"}" "$@"
"""


def _render_feishu_credential_directives(*roles: str) -> str:
    credential_by_role = {
        "agent": AGENT_APP_SECRET_CREDENTIAL,
        "listener": LISTENER_APP_SECRET_CREDENTIAL,
    }
    invalid = [role for role in roles if role not in credential_by_role]
    if invalid:
        raise ValueError(f"unsupported Feishu credential role: {invalid[0]}")
    lines = ["Environment=PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1"]
    lines.extend(
        f"LoadCredentialEncrypted={credential_by_role[role]}"
        for role in roles
    )
    return "\n".join(lines)


def _render_credential_directives(
    credential_names: Iterable[str],
    *,
    require_secure_feishu: bool,
) -> str:
    lines: list[str] = []
    if require_secure_feishu:
        lines.append("Environment=PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1")
    for name in credential_names:
        lines.append(f"LoadCredentialEncrypted={name}")
    return "\n".join(lines)


def _secure_feishu_exec(command: str, *, unit_name: str) -> str:
    """Make secure mode and the system credential path authoritative at exec."""

    if not unit_name.endswith(".service") or "/" in unit_name:
        raise ValueError("invalid systemd service name for secure Feishu exec")
    return (
        "/usr/bin/env PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 "
        f"CREDENTIALS_DIRECTORY=/run/credentials/{unit_name} {command}"
    )


def _credential_exec(
    command: str,
    *,
    unit_name: str,
    require_secure_feishu: bool,
    has_credentials: bool,
) -> str:
    if require_secure_feishu:
        return _secure_feishu_exec(command, unit_name=unit_name)
    if has_credentials:
        if not unit_name.endswith(".service") or "/" in unit_name:
            raise ValueError("invalid systemd service name for credential exec")
        return f"/usr/bin/env CREDENTIALS_DIRECTORY=/run/credentials/{unit_name} {command}"
    return command


def _resolved_lynx_credentials(
    *,
    enable_lynx_api: bool,
    include_secondary_token: bool = False,
    include_read_token: bool = False,
    include_read_secondary_token: bool = False,
) -> list[str]:
    if not enable_lynx_api:
        return []
    creds = [LYNX_API_TOKEN_CREDENTIAL]
    if include_secondary_token:
        creds.append(LYNX_API_SECONDARY_TOKEN_CREDENTIAL)
    if include_read_token:
        creds.append(LYNX_API_READ_TOKEN_CREDENTIAL)
    if include_read_secondary_token:
        creds.append(LYNX_API_READ_SECONDARY_TOKEN_CREDENTIAL)
    return creds


def render_service_unit(
    paths: InstallPaths,
    *,
    run_user: str,
    mode: str,
    require_feishu_agent: bool = True,
) -> str:
    if mode not in {"morning", "evening"}:
        raise ValueError(f"unsupported scheduled job mode: {mode}")
    description = (
        "portfolio-management morning Futu sync and NAV job"
        if mode == "morning"
        else "portfolio-management evening Futu holdings sync"
    )
    unit_name = SERVICE_NAME if mode == "morning" else EVENING_SERVICE_NAME
    schedule_script = paths.app_dir / "scripts" / "portfolio_scheduled_job.sh"
    cred_block = (
        f"\n{_render_feishu_credential_directives('agent')}"
        if require_feishu_agent
        else ""
    )
    exec_cmd = _credential_exec(
        f"/usr/bin/flock -n {SCHEDULE_LOCK_FILE} {schedule_script} {mode}",
        unit_name=unit_name,
        require_secure_feishu=require_feishu_agent,
        has_credentials=require_feishu_agent,
    )
    config_env_line = _format_systemd_env_line(
        "PORTFOLIO_CONFIG_FILE",
        str(_absolute_config_file(paths.config_file)),
    )
    return f"""[Unit]
Description={description}
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User={run_user}
WorkingDirectory={paths.app_dir}
Environment=TZ=Asia/Shanghai
{config_env_line}
Environment=APP_DIR={paths.app_dir}
Environment=PYTHON_BIN={paths.python_bin}
Environment=PORTFOLIO_PM_BIN={paths.launcher_path}
EnvironmentFile={paths.env_file}{cred_block}
ExecStart={exec_cmd}
"""


def render_cash_flow_service_unit(
    paths: InstallPaths,
    *,
    run_user: str,
    require_feishu_agent: bool = True,
) -> str:
    cred_block = (
        f"\n{_render_feishu_credential_directives('agent')}"
        if require_feishu_agent
        else ""
    )
    exec_cmd = _credential_exec(
        f"{paths.launcher_path} cash-flow effects scan --json",
        unit_name=CASH_FLOW_SERVICE_NAME,
        require_secure_feishu=require_feishu_agent,
        has_credentials=require_feishu_agent,
    )
    config_env_line = _format_systemd_env_line(
        "PORTFOLIO_CONFIG_FILE",
        str(_absolute_config_file(paths.config_file)),
    )
    return f"""[Unit]
Description=portfolio-management Cash Flow effect discovery
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User={run_user}
WorkingDirectory={paths.app_dir}
Environment=TZ=Asia/Shanghai
{config_env_line}
EnvironmentFile={paths.env_file}{cred_block}
ExecStart={exec_cmd}
"""


def render_api_service_unit(
    paths: InstallPaths,
    *,
    run_user: str,
    enable_lynx_api: bool = False,
    lynx_credentials: Iterable[str] | None = None,
    require_feishu_agent: bool = True,
) -> str:
    creds: list[str] = []
    if require_feishu_agent:
        creds.append(AGENT_APP_SECRET_CREDENTIAL)
    if enable_lynx_api:
        extra = (
            list(lynx_credentials)
            if lynx_credentials is not None
            else [LYNX_API_TOKEN_CREDENTIAL]
        )
        for name in extra:
            if name not in LYNX_CREDENTIAL_NAMES:
                raise ValueError(f"unsupported Lynx credential name: {name}")
            if name not in creds:
                creds.append(name)
    cred_lines = _render_credential_directives(
        creds,
        require_secure_feishu=require_feishu_agent,
    )
    cred_block = f"\n{cred_lines}" if cred_lines else ""
    exec_cmd = _credential_exec(
        f"{paths.python_bin} {paths.app_dir / 'scripts' / 'serve.py'} --host 127.0.0.1 --port 8765",
        unit_name=API_SERVICE_NAME,
        require_secure_feishu=require_feishu_agent,
        has_credentials=bool(creds),
    )
    config_env_line = _format_systemd_env_line(
        "PORTFOLIO_CONFIG_FILE",
        str(_absolute_config_file(paths.config_file)),
    )
    return f"""[Unit]
Description=portfolio-management loopback HTTP API
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User={run_user}
WorkingDirectory={paths.app_dir}
Environment=TZ=Asia/Shanghai
{config_env_line}
EnvironmentFile={paths.env_file}{cred_block}
ExecStart={exec_cmd}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def render_quality_service_unit(
    paths: InstallPaths,
    *,
    run_user: str,
    require_feishu_agent: bool = True,
) -> str:
    cred_block = (
        f"\n{_render_feishu_credential_directives('agent')}"
        if require_feishu_agent
        else ""
    )
    exec_cmd = _credential_exec(
        f"/usr/bin/flock -n {QUALITY_LOCK_FILE} {paths.launcher_path} quality refresh --json",
        unit_name=QUALITY_SERVICE_NAME,
        require_secure_feishu=require_feishu_agent,
        has_credentials=require_feishu_agent,
    )
    config_env_line = _format_systemd_env_line(
        "PORTFOLIO_CONFIG_FILE",
        str(_absolute_config_file(paths.config_file)),
    )
    return f"""[Unit]
Description=portfolio-management quality artifact refresh
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User={run_user}
WorkingDirectory={paths.app_dir}
Environment=TZ=Asia/Shanghai
{config_env_line}
EnvironmentFile={paths.env_file}{cred_block}
ExecStart={exec_cmd}
RuntimeMaxSec=300
"""


def render_receipt_service_unit(
    paths: InstallPaths,
    *,
    run_user: str,
    require_feishu_agent: bool = True,
) -> str:
    cred_block = (
        f"\n{_render_feishu_credential_directives('agent')}"
        if require_feishu_agent
        else ""
    )
    exec_cmd = _credential_exec(
        f"/usr/bin/flock -n {RECEIPT_LOCK_FILE} {paths.launcher_path} receipts dispatch --limit 100 --confirm --json",
        unit_name=RECEIPT_SERVICE_NAME,
        require_secure_feishu=require_feishu_agent,
        has_credentials=require_feishu_agent,
    )
    config_env_line = _format_systemd_env_line(
        "PORTFOLIO_CONFIG_FILE",
        str(_absolute_config_file(paths.config_file)),
    )
    return f"""[Unit]
Description=portfolio-management durable receipt dispatcher
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User={run_user}
WorkingDirectory={paths.app_dir}
Environment=TZ=Asia/Shanghai
{config_env_line}
EnvironmentFile={paths.env_file}{cred_block}
ExecStart={exec_cmd}
RuntimeMaxSec=60
"""


def render_sqlite_backup_service_unit(
    paths: InstallPaths,
    *,
    run_user: str,
    quiesce_mode: str = "online",
    timeout: int = DEFAULT_SQLITE_BACKUP_TIMEOUT,
) -> str:
    if quiesce_mode not in {"online", "maintenance"}:
        raise ValueError(f"unsupported SQLite backup quiesce mode: {quiesce_mode}")
    if timeout < 0:
        raise ValueError(f"SQLite backup timeout must be non-negative: {timeout}")
    schedule_script = paths.app_dir / "scripts" / "portfolio_scheduled_job.sh"
    config_env_line = _format_systemd_env_line(
        "PORTFOLIO_CONFIG_FILE",
        str(_absolute_config_file(paths.config_file)),
    )
    return f"""[Unit]
Description=portfolio-management SQLite consistent recovery backup
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User={run_user}
WorkingDirectory={paths.app_dir}
Environment=TZ=Asia/Shanghai
{config_env_line}
Environment=APP_DIR={paths.app_dir}
Environment=PYTHON_BIN={paths.python_bin}
Environment=PORTFOLIO_PM_BIN={paths.launcher_path}
Environment=PM_BACKUP_QUIESCE_MODE={quiesce_mode}
Environment=PM_BACKUP_TIMEOUT={timeout}
EnvironmentFile={paths.env_file}
ExecStart=/usr/bin/flock -n {SQLITE_BACKUP_LOCK_FILE} {schedule_script} sqlite-backup
RuntimeMaxSec=300
"""


def render_holdings_event_service_unit(paths: InstallPaths, *, run_user: str) -> str:
    config_env_line = _format_systemd_env_line(
        "PORTFOLIO_CONFIG_FILE",
        str(_absolute_config_file(paths.config_file)),
    )
    return f"""[Unit]
Description=portfolio-management Feishu holdings and cash-flow event listener
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User={run_user}
WorkingDirectory={paths.app_dir}
Environment=TZ=Asia/Shanghai
{config_env_line}
EnvironmentFile={paths.env_file}
{_render_feishu_credential_directives("agent", "listener")}
ExecStart={_secure_feishu_exec(f"{paths.launcher_path} events listen --confirm --json", unit_name=HOLDINGS_EVENT_SERVICE_NAME)}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def render_feishu_preflight_service_unit(
    paths: InstallPaths,
    *,
    run_user: str,
    storage_backend: str = "feishu",
    feishu_notifications_enabled: bool = True,
    enable_lynx_api: bool = False,
    lynx_credentials: Iterable[str] | None = None,
) -> str:
    config_env_line = _format_systemd_env_line(
        "PORTFOLIO_CONFIG_FILE",
        str(_absolute_config_file(paths.config_file)),
    )
    if storage_backend == "feishu" and not enable_lynx_api:
        return f"""[Unit]
Description=portfolio-management local Feishu credential preflight

[Service]
Type=oneshot
User={run_user}
WorkingDirectory={paths.app_dir}
Environment=TZ=Asia/Shanghai
{config_env_line}
EnvironmentFile={paths.env_file}
{_render_feishu_credential_directives("agent", "listener")}
ExecStart={_secure_feishu_exec(f"{paths.launcher_path} config doctor --require-secure-feishu --json", unit_name=FEISHU_PREFLIGHT_SERVICE_NAME)}
ExecStart={_secure_feishu_exec(f"{paths.launcher_path} events status --json", unit_name=FEISHU_PREFLIGHT_SERVICE_NAME)}
"""

    creds: list[str] = []
    require_secure_feishu = storage_backend == "feishu" or feishu_notifications_enabled
    if storage_backend == "feishu":
        creds.extend([AGENT_APP_SECRET_CREDENTIAL, LISTENER_APP_SECRET_CREDENTIAL])
    elif feishu_notifications_enabled:
        creds.append(AGENT_APP_SECRET_CREDENTIAL)
    if enable_lynx_api:
        extra = (
            list(lynx_credentials)
            if lynx_credentials is not None
            else [LYNX_API_TOKEN_CREDENTIAL]
        )
        for name in extra:
            if name not in LYNX_CREDENTIAL_NAMES:
                raise ValueError(f"unsupported Lynx credential name: {name}")
            if name not in creds:
                creds.append(name)

    cred_lines = _render_credential_directives(
        creds,
        require_secure_feishu=require_secure_feishu,
    )
    cred_block = f"\n{cred_lines}" if cred_lines else ""
    doctor_flags = "--require-secure-feishu --json" if require_secure_feishu else "--json"
    exec_lines = [
        f"ExecStart={_credential_exec(f'{paths.launcher_path} config doctor {doctor_flags}', unit_name=FEISHU_PREFLIGHT_SERVICE_NAME, require_secure_feishu=require_secure_feishu, has_credentials=bool(creds))}",
    ]
    if storage_backend == "feishu":
        exec_lines.append(
            f"ExecStart={_credential_exec(f'{paths.launcher_path} events status --json', unit_name=FEISHU_PREFLIGHT_SERVICE_NAME, require_secure_feishu=require_secure_feishu, has_credentials=bool(creds))}"
        )
    exec_block = "\n".join(exec_lines)
    return f"""[Unit]
Description=portfolio-management local Feishu credential preflight

[Service]
Type=oneshot
User={run_user}
WorkingDirectory={paths.app_dir}
Environment=TZ=Asia/Shanghai
{config_env_line}
EnvironmentFile={paths.env_file}{cred_block}
{exec_block}
"""


def render_timer_unit(*, on_calendar: str, service_name: str, description: str) -> str:
    return f"""[Unit]
Description={description}

[Timer]
OnCalendar={on_calendar}
Persistent=true
AccuracySec=1min
Unit={service_name}

[Install]
WantedBy=timers.target
"""


def render_interval_timer_unit(*, interval: str, service_name: str, description: str) -> str:
    return f"""[Unit]
Description={description}

[Timer]
OnBootSec=5min
OnUnitActiveSec={interval}
Persistent=true
AccuracySec=1min
Unit={service_name}

[Install]
WantedBy=timers.target
"""


def _unit_paths(paths: InstallPaths) -> dict[str, Path]:
    return {
        "morning_service": paths.systemd_dir / SERVICE_NAME,
        "morning_timer": paths.systemd_dir / TIMER_NAME,
        "evening_service": paths.systemd_dir / EVENING_SERVICE_NAME,
        "evening_timer": paths.systemd_dir / EVENING_TIMER_NAME,
        "cash_flow_service": paths.systemd_dir / CASH_FLOW_SERVICE_NAME,
        "cash_flow_timer": paths.systemd_dir / CASH_FLOW_TIMER_NAME,
        "api_service": paths.systemd_dir / API_SERVICE_NAME,
        "quality_service": paths.systemd_dir / QUALITY_SERVICE_NAME,
        "quality_timer": paths.systemd_dir / QUALITY_TIMER_NAME,
        "receipt_service": paths.systemd_dir / RECEIPT_SERVICE_NAME,
        "receipt_timer": paths.systemd_dir / RECEIPT_TIMER_NAME,
        "sqlite_backup_service": paths.systemd_dir / SQLITE_BACKUP_SERVICE_NAME,
        "sqlite_backup_timer": paths.systemd_dir / SQLITE_BACKUP_TIMER_NAME,
        "holdings_event_service": paths.systemd_dir / HOLDINGS_EVENT_SERVICE_NAME,
        "feishu_preflight_service": (
            paths.systemd_dir / FEISHU_PREFLIGHT_SERVICE_NAME
        ),
    }


def _is_systemd_weekday_spec(token: str) -> bool:
    if not token:
        return False
    for part in token.split(","):
        if not part:
            return False
        if ".." in part:
            bounds = part.split("..")
            if len(bounds) != 2:
                return False
            if bounds[0].lower() not in SYSTEMD_WEEKDAY_NAMES or bounds[1].lower() not in SYSTEMD_WEEKDAY_NAMES:
                return False
        elif part.lower() not in SYSTEMD_WEEKDAY_NAMES:
            return False
    return True


_ASCII_PRINTABLE_RE = re.compile(r"[ -~]+", re.ASCII)
_ASCII_NONNEGATIVE_INT_RE = re.compile(r"[0-9]+", re.ASCII)
_ASCII_DIGITS_4_RE = re.compile(r"[0-9]{1,4}", re.ASCII)
_ASCII_DIGITS_2_RE = re.compile(r"[0-9]{1,2}", re.ASCII)
_ASCII_DIGITS_6_RE = re.compile(r"[0-9]{1,6}", re.ASCII)
_TIMESPAN_TOKEN_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)([A-Za-zμ]*)", re.ASCII)


def _is_systemd_calendar_component(
    part: str,
    *,
    min_val: int,
    max_val: int,
    allow_tilde: bool = False,
    allow_frac: bool = False,
) -> bool:
    if not part or not _ASCII_PRINTABLE_RE.fullmatch(part):
        return False
    for item in part.split(","):
        if not item:
            return False
        body = item
        used_tilde = False
        if allow_tilde and body.startswith("~"):
            used_tilde = True
            body = body[1:]
            if not body:
                return False
        if "/" in body:
            pieces = body.split("/")
            if len(pieces) != 2 or not pieces[0]:
                return False
            raw_step = pieces[1]
            if not _ASCII_DIGITS_4_RE.fullmatch(raw_step):
                return False
            step = int(raw_step)
            if not (1 <= step <= max_val):
                return False
            body = pieces[0]
        if body == "*":
            if used_tilde:
                return False
            continue
        if ".." in body:
            bounds = body.split("..")
            if len(bounds) != 2:
                return False
            endpoints = bounds
        else:
            endpoints = [body]
        parsed_values: list[Decimal] = []
        for raw_num in endpoints:
            if allow_frac and "." in raw_num:
                whole, frac = raw_num.split(".", 1)
                if not _ASCII_DIGITS_2_RE.fullmatch(whole) or not _ASCII_DIGITS_6_RE.fullmatch(frac):
                    return False
                val = int(whole)
                exact_val = Decimal(raw_num)
            else:
                if not _ASCII_DIGITS_4_RE.fullmatch(raw_num):
                    return False
                val = int(raw_num)
                exact_val = Decimal(val)
            if not (min_val <= val <= max_val):
                return False
            parsed_values.append(exact_val)
        if len(parsed_values) == 2 and parsed_values[0] > parsed_values[1]:
            return False
    return True


def _is_systemd_date_spec(token: str) -> bool:
    if not token or token.startswith("-") or ":" in token or "-" not in token:
        return False
    parts = token.split("-")
    if len(parts) == 2:
        month, day = parts
        return _is_systemd_calendar_component(
            month, min_val=1, max_val=12
        ) and _is_systemd_calendar_component(
            day, min_val=1, max_val=31, allow_tilde=True
        )
    if len(parts) == 3:
        year, month, day = parts
        return (
            _is_systemd_calendar_component(year, min_val=0, max_val=9999)
            and _is_systemd_calendar_component(month, min_val=1, max_val=12)
            and _is_systemd_calendar_component(day, min_val=1, max_val=31, allow_tilde=True)
        )
    return False


def _is_systemd_time_spec(token: str) -> bool:
    if not token or "-" in token or ":" not in token:
        return False
    parts = token.split(":")
    if len(parts) not in {2, 3}:
        return False
    if not _is_systemd_calendar_component(parts[0], min_val=0, max_val=23):
        return False
    if not _is_systemd_calendar_component(parts[1], min_val=0, max_val=59):
        return False
    if len(parts) == 3 and not _is_systemd_calendar_component(
        parts[2], min_val=0, max_val=59, allow_frac=True
    ):
        return False
    return True


def _is_systemd_timezone(token: str) -> bool:
    if not token:
        return False
    if token in {"UTC", "GMT"}:
        return True
    try:
        ZoneInfo(token)
        return True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False


def _validate_on_calendar_expression(value: str, *, field_name: str) -> None:
    stripped = value.strip()
    if (
        not stripped
        or not _ASCII_PRINTABLE_RE.fullmatch(value)
        or stripped.startswith("-")
    ):
        raise ValueError(
            f"invalid installer parameter {field_name}: must be a valid single-line ASCII systemd OnCalendar expression"
        )
    if stripped.lower() in SYSTEMD_CALENDAR_SHORTHANDS:
        return
    tokens = stripped.split()
    if not (1 <= len(tokens) <= 4):
        raise ValueError(
            f"invalid installer parameter {field_name}: unsupported systemd OnCalendar expression {value!r}"
        )
    idx = 0
    matched_schedule = False
    if idx < len(tokens) and _is_systemd_weekday_spec(tokens[idx]):
        matched_schedule = True
        idx += 1
    if idx < len(tokens) and _is_systemd_date_spec(tokens[idx]):
        matched_schedule = True
        idx += 1
    if idx < len(tokens) and _is_systemd_time_spec(tokens[idx]):
        matched_schedule = True
        idx += 1
    if matched_schedule and idx < len(tokens) and _is_systemd_timezone(tokens[idx]):
        idx += 1
    if not matched_schedule or idx != len(tokens):
        raise ValueError(
            f"invalid installer parameter {field_name}: unsupported systemd OnCalendar expression {value!r}"
        )


def _validate_systemd_interval_expression(value: str, *, field_name: str) -> None:
    stripped = value.strip()
    if not stripped or "\n" in value or "\r" in value:
        raise ValueError(
            f"invalid installer parameter {field_name}: must be a valid single-line systemd time span"
        )
    tokens = stripped.split()
    for token in tokens:
        match = _TIMESPAN_TOKEN_RE.fullmatch(token)
        if not match:
            raise ValueError(
                f"invalid installer parameter {field_name}: unsupported systemd time span {value!r}"
            )
        unit = match.group(2)
        if unit and unit not in SYSTEMD_TIMESPAN_UNITS:
            raise ValueError(
                f"invalid installer parameter {field_name}: unsupported systemd time span {value!r}"
            )


def verify_systemd_calendar_expressions(
    calendar_specs: dict[str, str],
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., object] | None = None,
) -> dict[str, object]:
    """Validate OnCalendar expressions with host systemd-analyze when available."""
    command_path = which or shutil.which
    command_runner = runner or subprocess.run
    systemd_analyze = command_path("systemd-analyze")
    if not systemd_analyze:
        return {
            "verified": False,
            "skipped": True,
            "reason": "systemd-analyze unavailable",
        }
    for field_name, expression in calendar_specs.items():
        try:
            completed = command_runner(
                [systemd_analyze, "calendar", expression],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            raise ValueError(
                f"invalid installer parameter {field_name}: systemd-analyze calendar failed"
            ) from None
        if int(getattr(completed, "returncode", 1)) != 0:
            raise ValueError(
                f"invalid installer parameter {field_name}: systemd-analyze calendar rejected {expression!r}"
            )
    return {
        "verified": True,
        "skipped": False,
        "checked_fields": sorted(calendar_specs),
    }


def _iter_systemd_logical_lines(text: str) -> Iterable[tuple[str, bool, bool]]:
    """Yield (logical_line, had_continuation, dangling_continuation) for a systemd unit file."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    pending: list[str] | None = None
    for raw_line in lines:
        if raw_line.endswith("\r"):
            raw_line = raw_line[:-1]
        if pending is None:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith(("#", ";")):
                continue
            if raw_line.endswith("\\"):
                pending = [raw_line[:-1]]
            else:
                yield raw_line, False, False
            continue

        if raw_line.lstrip().startswith(("#", ";")):
            continue
        if raw_line.endswith("\\"):
            pending.append(raw_line[:-1])
        else:
            pending.append(raw_line)
            yield " ".join(pending), True, False
            pending = None

    if pending is not None:
        yield " ".join(pending), True, True


def _parse_systemd_environment_assignments(raw_value: str) -> list[tuple[str, str]]:
    """Parse systemd Environment= assignments, failing closed on unsupported or malformed syntax."""
    if not raw_value.strip():
        raise ValueError("empty Environment= reset")

    tokens: list[str] = []
    current: list[str] = []
    in_token = False
    quote: str | None = None
    index = 0
    length = len(raw_value)

    while index < length:
        ch = raw_value[index]
        if quote is None:
            if ch in " \t\r\n":
                if in_token:
                    tokens.append("".join(current))
                    current = []
                    in_token = False
                index += 1
            elif ch in ("'", '"'):
                quote = ch
                in_token = True
                index += 1
            elif ch == "\\":
                if index + 1 >= length:
                    raise ValueError("unterminated escape sequence")
                next_ch = raw_value[index + 1]
                if next_ch in ("\\", '"', "'", " "):
                    current.append(next_ch)
                    in_token = True
                    index += 2
                else:
                    raise ValueError(f"unsupported escape sequence \\{next_ch}")
            else:
                current.append(ch)
                in_token = True
                index += 1
        elif quote == '"':
            if ch == '"':
                quote = None
                index += 1
            elif ch == "\\":
                if index + 1 >= length:
                    raise ValueError("unterminated escape sequence")
                next_ch = raw_value[index + 1]
                if next_ch in ("\\", '"', "'"):
                    current.append(next_ch)
                    index += 2
                else:
                    raise ValueError(f"unsupported escape sequence \\{next_ch}")
            else:
                current.append(ch)
                index += 1
        else:
            if ch == "'":
                quote = None
                index += 1
            elif ch == "\\":
                raise ValueError("unsupported escape sequence inside single quotes")
            else:
                current.append(ch)
                index += 1

    if quote is not None:
        raise ValueError("unclosed quote")
    if in_token:
        tokens.append("".join(current))

    assignments: list[tuple[str, str]] = []
    for token in tokens:
        if "=" not in token:
            raise ValueError(f"malformed assignment without '=': {token!r}")
        key, value = token.split("=", 1)
        if not key or any(ch.isspace() for ch in key):
            raise ValueError(f"invalid environment variable name: {key!r}")
        assignments.append((key, value))
    return assignments


def _read_existing_sqlite_backup_unit_settings(units: dict[str, Path]) -> dict[str, object]:
    """Read preserved SQLite backup unit settings from existing systemd units if installed."""
    preserved: dict[str, object] = {
        "quiesce_mode": None,
        "timeout": None,
        "on_calendar": None,
    }
    service_path = units["sqlite_backup_service"]
    try:
        service_text: str | None = service_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        service_text = None
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(
            f"failed to read existing SQLite backup service unit {service_path}: {exc}"
        ) from exc

    if service_text is not None:
        in_service = False
        saw_service_section = False
        for logical_line, had_continuation, dangling_continuation in _iter_systemd_logical_lines(
            service_text
        ):
            stripped = logical_line.strip()
            if not stripped:
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                if had_continuation:
                    raise RuntimeError(
                        f"failed to parse existing SQLite backup service unit {service_path}: "
                        "unsupported line continuation on section header"
                    )
                in_service = stripped == "[Service]"
                if in_service:
                    saw_service_section = True
                continue
            if not in_service or "=" not in logical_line:
                continue
            directive, _, raw_assignment = logical_line.lstrip().partition("=")
            if directive.strip() != "Environment":
                continue
            if dangling_continuation:
                raise RuntimeError(
                    f"failed to parse existing SQLite backup service unit {service_path}: "
                    "unsupported line continuation in Environment="
                )
            try:
                assignments = _parse_systemd_environment_assignments(raw_assignment)
            except ValueError as exc:
                raise RuntimeError(
                    f"failed to parse existing SQLite backup service unit {service_path}: "
                    f"invalid Environment= syntax ({exc})"
                ) from exc
            if had_continuation:
                if any(
                    key in {"PM_BACKUP_QUIESCE_MODE", "PM_BACKUP_TIMEOUT"}
                    for key, _ in assignments
                ):
                    raise RuntimeError(
                        f"failed to parse existing SQLite backup service unit {service_path}: "
                        "unsupported line continuation in Environment="
                    )
                continue
            for key, value in assignments:
                if key == "PM_BACKUP_QUIESCE_MODE":
                    if preserved["quiesce_mode"] is not None:
                        raise RuntimeError(
                            f"multiple PM_BACKUP_QUIESCE_MODE entries in existing SQLite backup service unit "
                            f"{service_path}: cannot losslessly preserve multiple settings"
                        )
                    if value not in {"online", "maintenance"}:
                        raise RuntimeError(
                            f"invalid PM_BACKUP_QUIESCE_MODE in existing SQLite backup service unit "
                            f"{service_path}: {value!r}"
                        )
                    preserved["quiesce_mode"] = value
                elif key == "PM_BACKUP_TIMEOUT":
                    if preserved["timeout"] is not None:
                        raise RuntimeError(
                            f"multiple PM_BACKUP_TIMEOUT entries in existing SQLite backup service unit "
                            f"{service_path}: cannot losslessly preserve multiple settings"
                        )
                    if not _ASCII_NONNEGATIVE_INT_RE.fullmatch(value):
                        raise RuntimeError(
                            f"invalid PM_BACKUP_TIMEOUT in existing SQLite backup service unit "
                            f"{service_path}: {value!r}"
                        )
                    try:
                        preserved["timeout"] = int(value)
                    except ValueError as exc:
                        raise RuntimeError(
                            f"invalid PM_BACKUP_TIMEOUT in existing SQLite backup service unit "
                            f"{service_path}: {value!r}"
                        ) from exc
        if (
            not saw_service_section
            or preserved["quiesce_mode"] is None
            or preserved["timeout"] is None
        ):
            raise RuntimeError(
                f"failed to parse existing SQLite backup service unit {service_path}: "
                "missing required [Service] PM_BACKUP_QUIESCE_MODE or PM_BACKUP_TIMEOUT"
            )

    timer_path = units["sqlite_backup_timer"]
    try:
        timer_text: str | None = timer_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        timer_text = None
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(
            f"failed to read existing SQLite backup timer unit {timer_path}: {exc}"
        ) from exc

    if timer_text is not None:
        in_timer = False
        saw_timer_section = False
        on_calendar_count = 0
        saw_empty_on_calendar = False
        for logical_line, had_continuation, dangling_continuation in _iter_systemd_logical_lines(
            timer_text
        ):
            stripped = logical_line.strip()
            if not stripped:
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                if had_continuation:
                    raise RuntimeError(
                        f"failed to parse existing SQLite backup timer unit {timer_path}: "
                        "unsupported line continuation on section header"
                    )
                in_timer = stripped == "[Timer]"
                if in_timer:
                    saw_timer_section = True
                continue
            if not in_timer or "=" not in logical_line:
                continue
            directive, _, raw_value = logical_line.lstrip().partition("=")
            if directive.strip() != "OnCalendar":
                continue
            on_calendar_count += 1
            if on_calendar_count > 1:
                raise RuntimeError(
                    f"multiple OnCalendar entries in existing SQLite backup timer unit "
                    f"{timer_path}: cannot losslessly preserve multiple schedules"
                )
            if had_continuation or dangling_continuation:
                raise RuntimeError(
                    f"failed to parse existing SQLite backup timer unit {timer_path}: "
                    "unsupported line continuation in OnCalendar="
                )
            candidate = raw_value.strip()
            if not candidate:
                saw_empty_on_calendar = True
                preserved["on_calendar"] = None
            else:
                preserved["on_calendar"] = candidate
        if not saw_timer_section or preserved["on_calendar"] is None:
            detail = (
                "unsupported empty OnCalendar= reset"
                if saw_empty_on_calendar
                else "missing required [Timer] OnCalendar"
            )
            raise RuntimeError(
                f"failed to parse existing SQLite backup timer unit {timer_path}: {detail}"
            )

    return preserved


def _resolve_sqlite_backup_unit_settings(
    args,
    units: dict[str, Path],
) -> tuple[str, int, str]:
    """Resolve backup unit settings: explicit CLI override > existing installed unit > default."""
    existing = _read_existing_sqlite_backup_unit_settings(units)

    raw_mode = getattr(args, "sqlite_backup_quiesce_mode", None)
    if raw_mode is None:
        quiesce_mode = str(existing["quiesce_mode"] or "online")
    else:
        quiesce_mode = str(raw_mode)
    if quiesce_mode not in {"online", "maintenance"}:
        raise ValueError(f"unsupported SQLite backup quiesce mode: {quiesce_mode}")

    raw_timeout = getattr(args, "sqlite_backup_timeout", None)
    if raw_timeout is None:
        timeout = (
            int(existing["timeout"])
            if existing["timeout"] is not None
            else DEFAULT_SQLITE_BACKUP_TIMEOUT
        )
    else:
        if isinstance(raw_timeout, bool):
            raise ValueError(
                f"SQLite backup timeout must be a non-negative integer: {raw_timeout}"
            )
        try:
            timeout = int(raw_timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"SQLite backup timeout must be a non-negative integer: {raw_timeout}"
            ) from exc
    if timeout < 0:
        raise ValueError(f"SQLite backup timeout must be non-negative: {timeout}")

    raw_calendar = getattr(args, "sqlite_backup_on_calendar", None)
    if raw_calendar is None:
        on_calendar = str(existing["on_calendar"] or DEFAULT_SQLITE_BACKUP_ON_CALENDAR)
    else:
        on_calendar = str(raw_calendar)
    _validate_on_calendar_expression(
        on_calendar,
        field_name="sqlite_backup_on_calendar",
    )
    return quiesce_mode, timeout, on_calendar


def _validate_install_args(args) -> None:
    """Validate installer parameters before any filesystem or systemd side effects."""
    raw_quiesce_mode = getattr(args, "sqlite_backup_quiesce_mode", None)
    if raw_quiesce_mode is not None:
        quiesce_mode = str(raw_quiesce_mode)
        if quiesce_mode not in {"online", "maintenance"}:
            raise ValueError(f"unsupported SQLite backup quiesce mode: {quiesce_mode}")
    raw_timeout = getattr(args, "sqlite_backup_timeout", None)
    if raw_timeout is not None:
        if isinstance(raw_timeout, bool):
            raise ValueError(f"SQLite backup timeout must be a non-negative integer: {raw_timeout}")
        try:
            timeout = int(raw_timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"SQLite backup timeout must be a non-negative integer: {raw_timeout}"
            ) from exc
        if timeout < 0:
            raise ValueError(f"SQLite backup timeout must be non-negative: {timeout}")
    run_user = str(getattr(args, "run_user", ""))
    if not run_user.strip() or "\n" in run_user or "\r" in run_user:
        raise ValueError("invalid installer parameter run_user: must be a non-empty single line")
    for field_name in (
        "morning_on_calendar",
        "evening_on_calendar",
        "cash_flow_on_calendar",
    ):
        _validate_on_calendar_expression(
            str(getattr(args, field_name, "")),
            field_name=field_name,
        )
    raw_backup_calendar = getattr(args, "sqlite_backup_on_calendar", None)
    if raw_backup_calendar is not None:
        _validate_on_calendar_expression(
            str(raw_backup_calendar),
            field_name="sqlite_backup_on_calendar",
        )
    for field_name in (
        "quality_refresh_interval",
        "receipt_dispatch_interval",
    ):
        _validate_systemd_interval_expression(
            str(getattr(args, field_name, "")),
            field_name=field_name,
        )


def _resolve_plan_flags(args, paths: InstallPaths) -> dict[str, object]:
    _validate_install_args(args)
    units = _unit_paths(paths)
    (
        unit_backup_quiesce_mode,
        unit_backup_timeout,
        unit_backup_on_calendar,
    ) = _resolve_sqlite_backup_unit_settings(args, units)
    profile = _read_config_deployment_profile(
        paths.config_file,
        env_file=paths.env_file,
        app_dir=paths.app_dir,
    )
    storage_backend = str(profile["storage_backend"])
    feishu_notifications_enabled = bool(profile["feishu_notifications_enabled"])
    lynx_api_enabled = bool(getattr(args, "enable_lynx_api", False)) or bool(
        profile["lynx_api_enabled"]
    )
    backup_quiesce_enabled = bool(profile["backup_quiesce_enabled"])
    effective_backup_quiesce_mode = str(
        profile["backup_quiesce_mode_override"] or unit_backup_quiesce_mode
    )
    env_backup_timeout = profile["backup_timeout_override"]
    if env_backup_timeout is not None:
        effective_backup_timeout_float = float(env_backup_timeout)
        effective_backup_timeout: int | float = (
            int(effective_backup_timeout_float)
            if effective_backup_timeout_float.is_integer()
            else effective_backup_timeout_float
        )
    else:
        effective_backup_timeout = unit_backup_timeout
    if (
        effective_backup_quiesce_mode == "online"
        and effective_backup_timeout > ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"SQLite online backup timeout ({effective_backup_timeout}s) exceeds maximum "
            f"supported online quiesce window ({int(ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS)}s; "
            "ONLINE_QUIESCE_TIMEOUT_EXCEEDED)"
        )
    lynx_credentials = _resolved_lynx_credentials(
        enable_lynx_api=lynx_api_enabled,
        include_secondary_token=bool(getattr(args, "include_lynx_secondary_token", False)),
        include_read_token=bool(getattr(args, "include_lynx_read_token", False)),
        include_read_secondary_token=bool(
            getattr(args, "include_lynx_read_secondary_token", False)
        ),
    )
    require_feishu_agent = storage_backend == "feishu" or feishu_notifications_enabled
    required_feishu_credentials: list[str] = []
    if storage_backend == "feishu":
        required_feishu_credentials = list(FEISHU_CREDENTIAL_NAMES)
    elif feishu_notifications_enabled:
        required_feishu_credentials = [AGENT_APP_SECRET_CREDENTIAL]
    required_credentials = [*required_feishu_credentials, *lynx_credentials]
    return {
        "storage_backend": storage_backend,
        "feishu_notifications_enabled": feishu_notifications_enabled,
        "lynx_api_enabled": lynx_api_enabled,
        "backup_quiesce_enabled": backup_quiesce_enabled,
        "sqlite_backup_quiesce_mode": unit_backup_quiesce_mode,
        "sqlite_backup_timeout": unit_backup_timeout,
        "sqlite_backup_on_calendar": unit_backup_on_calendar,
        "effective_sqlite_backup_quiesce_mode": effective_backup_quiesce_mode,
        "effective_sqlite_backup_timeout": effective_backup_timeout,
        "lynx_credentials": lynx_credentials,
        "require_feishu_agent": require_feishu_agent,
        "required_feishu_credentials": required_feishu_credentials,
        "required_credentials": required_credentials,
    }


def _build_plan_from_resolved(
    args,
    *,
    paths: InstallPaths,
    units: dict[str, Path],
    flags: dict[str, object],
    legacy_role_sources: list[dict[str, str]],
    plaintext_feishu_shadows: list[dict[str, str]],
    plaintext_lynx_shadows: list[dict[str, str]],
) -> dict:
    storage_backend = str(flags["storage_backend"])
    feishu_notifications_enabled = bool(flags["feishu_notifications_enabled"])
    lynx_api_enabled = bool(flags["lynx_api_enabled"])
    lynx_credentials = list(flags["lynx_credentials"])
    required_feishu_credentials = list(flags["required_feishu_credentials"])
    if storage_backend == "sqlite":
        required_role_keys = (
            ["feishu.agent.app_id", "feishu.agent.open_id"]
            if feishu_notifications_enabled
            else []
        )
    else:
        required_role_keys = [
            "feishu.agent.app_id",
            "feishu.agent.open_id",
            "feishu.listener.app_id",
        ]
    return {
        "success": True,
        "dry_run": not bool(args.apply),
        "storage_backend": storage_backend,
        "paths": {
            "app_dir": str(paths.app_dir),
            "config_file": str(paths.config_file),
            "env_file": str(paths.env_file),
            "data_dir": str(paths.data_dir),
            "reports_dir": str(paths.reports_dir),
            "morning_service": str(units["morning_service"]),
            "morning_timer": str(units["morning_timer"]),
            "evening_service": str(units["evening_service"]),
            "evening_timer": str(units["evening_timer"]),
            "cash_flow_service": str(units["cash_flow_service"]),
            "cash_flow_timer": str(units["cash_flow_timer"]),
            "api_service": str(units["api_service"]),
            "quality_service": str(units["quality_service"]),
            "quality_timer": str(units["quality_timer"]),
            "receipt_service": str(units["receipt_service"]),
            "receipt_timer": str(units["receipt_timer"]),
            "sqlite_backup_service": str(units["sqlite_backup_service"]),
            "sqlite_backup_timer": str(units["sqlite_backup_timer"]),
            "holdings_event_service": str(units["holdings_event_service"]),
            "feishu_preflight_service": str(units["feishu_preflight_service"]),
            "python_bin": str(paths.python_bin),
            "launcher": str(paths.launcher_path),
        },
        "directories": [
            str(paths.config_dir),
            str(paths.data_dir),
            str(paths.reports_dir),
            str(paths.systemd_dir),
            str(paths.launcher_path.parent),
        ],
        "files": [
            {
                "path": str(paths.config_file),
                "mode": "0600",
                "overwrite": False,
                "required_before_apply": True,
            },
            {"path": str(paths.env_file), "mode": "0600", "overwrite": False},
            {"path": str(paths.launcher_path), "mode": "0755", "overwrite": True},
            *[
                {"path": str(path), "mode": "0644", "overwrite": True}
                for path in units.values()
            ],
        ],
        "systemd": {
            "enable_timers": bool(args.enable_timer),
            "enable_api_service": bool(args.enable_api_service),
            "enable_quality_timer": bool(args.enable_quality_timer),
            "enable_sqlite_backup_timer": bool(
                getattr(args, "enable_sqlite_backup_timer", False)
            ),
            "enable_holdings_event_service": bool(args.enable_holdings_event_listener),
            "lock_file": SCHEDULE_LOCK_FILE,
            "morning": {
                "timer": TIMER_NAME,
                "service": SERVICE_NAME,
                "on_calendar": args.morning_on_calendar,
                "mode": "morning",
            },
            "evening": {
                "timer": EVENING_TIMER_NAME,
                "service": EVENING_SERVICE_NAME,
                "on_calendar": args.evening_on_calendar,
                "mode": "evening",
            },
            "cash_flow": {
                "timer": CASH_FLOW_TIMER_NAME,
                "service": CASH_FLOW_SERVICE_NAME,
                "on_calendar": args.cash_flow_on_calendar,
                "mode": "scan",
            },
            "api": {
                "service": API_SERVICE_NAME,
                "host": "127.0.0.1",
                "port": 8765,
            },
            "quality": {
                "timer": QUALITY_TIMER_NAME,
                "service": QUALITY_SERVICE_NAME,
                "interval": args.quality_refresh_interval,
            },
            "receipts": {
                "timer": RECEIPT_TIMER_NAME,
                "service": RECEIPT_SERVICE_NAME,
                "interval": args.receipt_dispatch_interval,
            },
            "sqlite_backup": {
                "timer": SQLITE_BACKUP_TIMER_NAME,
                "service": SQLITE_BACKUP_SERVICE_NAME,
                "on_calendar": str(flags["sqlite_backup_on_calendar"]),
                "mode": "sqlite-backup",
                "quiesce_mode": str(flags["sqlite_backup_quiesce_mode"]),
                "effective_quiesce_mode": str(
                    flags["effective_sqlite_backup_quiesce_mode"]
                ),
                "online_quiesce_enabled": bool(flags["backup_quiesce_enabled"]),
                "timeout": int(flags["sqlite_backup_timeout"]),
                "effective_timeout": flags["effective_sqlite_backup_timeout"],
                "lock_file": SQLITE_BACKUP_LOCK_FILE,
            },
            "holdings_events": {
                "service": HOLDINGS_EVENT_SERVICE_NAME,
                "enabled": bool(args.enable_holdings_event_listener),
            },
            "lynx_credentials": {
                "enabled": lynx_api_enabled,
                "credential_names": lynx_credentials,
            },
            "feishu_credentials": {
                "credential_names": required_feishu_credentials,
                "capability": {
                    "required": bool(required_feishu_credentials or lynx_credentials),
                    "verified": False,
                    "checks": [
                        "systemd-creds",
                        "systemd-analyze verify",
                        "LoadCredentialEncrypted",
                    ],
                },
                "preflight_service": FEISHU_PREFLIGHT_SERVICE_NAME,
                "preflight_enabled": False,
                "preflight_required_before_activation": True,
            },
            "feishu_role_mapping": {
                "required_before_apply": True,
                "verified": False,
                "required_keys": required_role_keys,
            },
        },
        "legacy_feishu_role_sources": {
            "source": str(_as_path(args.options_monitor_env_file)),
            "target": str(paths.env_file),
            "detected": list(legacy_role_sources),
            "copied": False,
            "values_read": False,
        },
        "plaintext_feishu_shadows": {
            "detected": list(plaintext_feishu_shadows),
            "requires_separate_cleanup": True,
        },
        "plaintext_lynx_shadows": {
            "detected": list(plaintext_lynx_shadows),
            "requires_separate_cleanup": True,
        },
    }


def build_plan(args) -> dict:
    paths = build_paths(args)
    units = _unit_paths(paths)
    flags = _resolve_plan_flags(args, paths)
    legacy_role_sources = [
        *detect_legacy_feishu_role_env_keys(
            args.options_monitor_env_file,
            location="options_monitor_env",
        ),
        *detect_legacy_feishu_role_env_keys(
            paths.env_file,
            location="target_env",
        ),
    ]
    plaintext_feishu_shadows = detect_plaintext_feishu_shadows(
        paths,
        options_monitor_env_file=args.options_monitor_env_file,
    )
    plaintext_lynx_shadows = detect_plaintext_lynx_shadows(paths)
    return _build_plan_from_resolved(
        args,
        paths=paths,
        units=units,
        flags=flags,
        legacy_role_sources=legacy_role_sources,
        plaintext_feishu_shadows=plaintext_feishu_shadows,
        plaintext_lynx_shadows=plaintext_lynx_shadows,
    )

def _write_text(path: Path, content: str, *, mode: int, overwrite: bool) -> str:
    if path.exists() and not overwrite:
        return "skipped_exists"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return "written"


def _mkdirs(paths: Iterable[Path]) -> list[str]:
    created = []
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)
        created.append(str(path))
    return created


def _prepare_runtime_ownership(paths: InstallPaths, *, run_user: str) -> list[str]:
    """Make runtime state writable by the systemd service identity."""
    if os.geteuid() != 0:
        return []
    targets = [paths.data_dir, paths.reports_dir]
    for db_name in (
        "pm_operation_state.sqlite3",
        "portfolio.sqlite3",
        "cash_flow_effects.sqlite3",
    ):
        db_file = paths.data_dir / db_name
        targets.extend([
            candidate
            for candidate in (
                db_file,
                Path(f"{db_file}-wal"),
                Path(f"{db_file}-shm"),
            )
            if candidate.exists()
        ])
    commands = []
    for target in targets:
        command = ["chown", run_user, str(target)]
        subprocess.run(command, check=True)
        commands.append(" ".join(command))
    for directory in (paths.data_dir, paths.reports_dir):
        directory.chmod(0o750)
    return commands


def verify_encrypted_credential_presence(
    *,
    store_dir: Path | None = None,
    credential_names: Iterable[str] | None = None,
) -> dict[str, object]:
    """Verify only name and regular-file metadata; never read credential bytes."""

    directory = store_dir or ENCRYPTED_CREDENTIAL_STORE_DIR
    names = (
        list(FEISHU_CREDENTIAL_NAMES)
        if credential_names is None
        else list(credential_names)
    )
    missing_or_invalid = []
    for credential_name in names:
        path = directory / credential_name
        try:
            metadata = path.lstat()
        except OSError:
            missing_or_invalid.append(credential_name)
            continue
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_size <= 0
        ):
            missing_or_invalid.append(credential_name)
    if missing_or_invalid:
        raise RuntimeError(
            "missing or invalid encrypted credential: "
            + ", ".join(missing_or_invalid)
        )
    return {
        "verified": True,
        "credential_names": names,
        "values_read": False,
    }


def _render_systemd_credential_capability_probe(
    credential_names: Iterable[str] | None = None,
) -> str:
    if credential_names is None:
        directives = _render_feishu_credential_directives("agent", "listener")
    else:
        directives = _render_credential_directives(
            credential_names,
            require_secure_feishu=any(
                name in FEISHU_CREDENTIAL_NAMES for name in credential_names
            ),
        )
    return f"""[Unit]
Description=portfolio-management systemd credential capability probe

[Service]
Type=oneshot
{directives}
ExecStart=/bin/true
"""


def verify_systemd_credential_capability(
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., object] | None = None,
    credential_names: Iterable[str] | None = None,
) -> dict[str, object]:
    """Prove exact unit syntax before any installation target is written."""

    command_path = which or shutil.which
    command_runner = runner or subprocess.run
    if not command_path("systemd-creds"):
        raise RuntimeError(
            "systemd credential capability unavailable: systemd-creds"
        )
    systemd_analyze = command_path("systemd-analyze")
    if not systemd_analyze:
        raise RuntimeError(
            "systemd credential capability unavailable: systemd-analyze"
        )
    try:
        with tempfile.TemporaryDirectory(prefix="pm-systemd-credential-probe-") as tmp:
            unit_path = Path(tmp) / "portfolio-credential-probe.service"
            unit_path.write_text(
                _render_systemd_credential_capability_probe(credential_names),
                encoding="utf-8",
            )
            completed = command_runner(
                [systemd_analyze, "verify", str(unit_path)],
                check=False,
                capture_output=True,
                text=True,
            )
    except OSError:
        raise RuntimeError(
            "systemd credential capability unavailable: verify failed"
        ) from None
    if int(getattr(completed, "returncode", 1)) != 0:
        raise RuntimeError(
            "systemd credential capability unavailable: unsupported unit syntax"
        )
    return {
        "required": True,
        "verified": True,
        "checks": [
            "systemd-creds",
            "systemd-analyze verify",
            "LoadCredentialEncrypted",
        ],
    }


def apply_install(args) -> dict:
    paths = build_paths(args)
    units = _unit_paths(paths)
    if args.overwrite_config:
        raise RuntimeError(
            "--overwrite-config is disabled: prepare and verify the canonical "
            "Agent/Listener mapping before --apply"
        )
    _validate_install_args(args)
    rendered_env = render_env_file(paths)
    legacy_role_sources = [
        *detect_legacy_feishu_role_env_keys(
            args.options_monitor_env_file,
            location="options_monitor_env",
        ),
        *detect_legacy_feishu_role_env_keys(
            paths.env_file,
            location="target_env",
        ),
    ]
    flags = _resolve_plan_flags(args, paths)
    storage_backend = str(flags["storage_backend"])
    feishu_notifications_enabled = bool(flags["feishu_notifications_enabled"])
    lynx_api_enabled = bool(flags["lynx_api_enabled"])
    backup_quiesce_enabled = bool(flags["backup_quiesce_enabled"])
    unit_backup_quiesce_mode = str(flags["sqlite_backup_quiesce_mode"])
    unit_backup_timeout = int(flags["sqlite_backup_timeout"])
    unit_backup_on_calendar = str(flags["sqlite_backup_on_calendar"])
    effective_backup_quiesce_mode = str(flags["effective_sqlite_backup_quiesce_mode"])
    lynx_credentials = list(flags["lynx_credentials"])
    require_feishu_agent = bool(flags["require_feishu_agent"])
    required_credentials = list(flags["required_credentials"])

    plaintext_lynx = detect_plaintext_lynx_shadows(paths)
    if plaintext_lynx:
        locations = ", ".join(
            f"{item['location']}:{item['key']}" for item in plaintext_lynx
        )
        raise RuntimeError(
            "Lynx API configuration not verified: plaintext token key detected in "
            f"{locations}; remove token keys from YAML/env and deliver via systemd encrypted credentials"
        )
    if storage_backend == "sqlite" and args.enable_holdings_event_listener:
        raise RuntimeError(
            "Feishu holdings event listener cannot be enabled when storage.backend=sqlite"
        )
    if (
        getattr(args, "enable_sqlite_backup_timer", False)
        and effective_backup_quiesce_mode == "online"
        and not backup_quiesce_enabled
    ):
        raise RuntimeError(
            "SQLite online backup timer cannot be enabled when service.backup_quiesce.enabled "
            "is false; enable service.backup_quiesce.enabled: true "
            "(or PM_BACKUP_ONLINE_QUIESCE_ENABLED=true) before enabling, or use "
            "--sqlite-backup-quiesce-mode maintenance"
        )
    role_mapping = verify_feishu_role_mapping(
        paths.config_file,
        env_file=paths.env_file,
        storage_backend=storage_backend,
        feishu_notifications_enabled=feishu_notifications_enabled,
    )
    if required_credentials == list(FEISHU_CREDENTIAL_NAMES):
        credential_presence = verify_encrypted_credential_presence()
        credential_capability = verify_systemd_credential_capability()
    elif required_credentials:
        credential_presence = verify_encrypted_credential_presence(
            credential_names=required_credentials,
        )
        credential_capability = verify_systemd_credential_capability(
            credential_names=required_credentials,
        )
    else:
        credential_presence = {
            "verified": True,
            "credential_names": [],
            "values_read": False,
        }
        credential_capability = {
            "required": False,
            "verified": True,
            "checks": [],
        }

    verify_systemd_calendar_expressions(
        {
            "morning_on_calendar": args.morning_on_calendar,
            "evening_on_calendar": args.evening_on_calendar,
            "cash_flow_on_calendar": args.cash_flow_on_calendar,
            "sqlite_backup_on_calendar": unit_backup_on_calendar,
        }
    )

    # Render all assets in memory before any directory creation, ownership changes, or writes.
    pending_writes: list[tuple[Path, str, int, bool]] = [
        (paths.env_file, rendered_env, 0o600, False),
        (paths.launcher_path, render_launcher(paths), 0o755, True),
        (
            units["morning_service"],
            render_service_unit(
                paths,
                run_user=args.run_user,
                mode="morning",
                require_feishu_agent=require_feishu_agent,
            ),
            0o644,
            True,
        ),
        (
            units["morning_timer"],
            render_timer_unit(
                on_calendar=args.morning_on_calendar,
                service_name=SERVICE_NAME,
                description="Run portfolio-management morning sync and NAV job",
            ),
            0o644,
            True,
        ),
        (
            units["evening_service"],
            render_service_unit(
                paths,
                run_user=args.run_user,
                mode="evening",
                require_feishu_agent=require_feishu_agent,
            ),
            0o644,
            True,
        ),
        (
            units["evening_timer"],
            render_timer_unit(
                on_calendar=args.evening_on_calendar,
                service_name=EVENING_SERVICE_NAME,
                description="Run portfolio-management evening Futu holdings sync",
            ),
            0o644,
            True,
        ),
        (
            units["cash_flow_service"],
            render_cash_flow_service_unit(
                paths,
                run_user=args.run_user,
                require_feishu_agent=require_feishu_agent,
            ),
            0o644,
            True,
        ),
        (
            units["cash_flow_timer"],
            render_timer_unit(
                on_calendar=args.cash_flow_on_calendar,
                service_name=CASH_FLOW_SERVICE_NAME,
                description="Run portfolio-management Cash Flow scan every 15 minutes",
            ),
            0o644,
            True,
        ),
        (
            units["api_service"],
            render_api_service_unit(
                paths,
                run_user=args.run_user,
                enable_lynx_api=lynx_api_enabled,
                lynx_credentials=lynx_credentials,
                require_feishu_agent=require_feishu_agent,
            ),
            0o644,
            True,
        ),
        (
            units["quality_service"],
            render_quality_service_unit(
                paths,
                run_user=args.run_user,
                require_feishu_agent=require_feishu_agent,
            ),
            0o644,
            True,
        ),
        (
            units["quality_timer"],
            render_interval_timer_unit(
                interval=args.quality_refresh_interval,
                service_name=QUALITY_SERVICE_NAME,
                description="Refresh portfolio-management quality artifact",
            ),
            0o644,
            True,
        ),
        (
            units["receipt_service"],
            render_receipt_service_unit(
                paths,
                run_user=args.run_user,
                require_feishu_agent=require_feishu_agent,
            ),
            0o644,
            True,
        ),
        (
            units["receipt_timer"],
            render_interval_timer_unit(
                interval=args.receipt_dispatch_interval,
                service_name=RECEIPT_SERVICE_NAME,
                description="Retry portfolio-management durable receipts",
            ),
            0o644,
            True,
        ),
        (
            units["sqlite_backup_service"],
            render_sqlite_backup_service_unit(
                paths,
                run_user=args.run_user,
                quiesce_mode=unit_backup_quiesce_mode,
                timeout=unit_backup_timeout,
            ),
            0o644,
            True,
        ),
        (
            units["sqlite_backup_timer"],
            render_timer_unit(
                on_calendar=unit_backup_on_calendar,
                service_name=SQLITE_BACKUP_SERVICE_NAME,
                description="Create portfolio-management SQLite consistent recovery backup",
            ),
            0o644,
            True,
        ),
        (
            units["holdings_event_service"],
            render_holdings_event_service_unit(paths, run_user=args.run_user),
            0o644,
            True,
        ),
        (
            units["feishu_preflight_service"],
            render_feishu_preflight_service_unit(
                paths,
                run_user=args.run_user,
                storage_backend=storage_backend,
                feishu_notifications_enabled=feishu_notifications_enabled,
                enable_lynx_api=lynx_api_enabled,
                lynx_credentials=lynx_credentials,
            ),
            0o644,
            True,
        ),
    ]

    result = _build_plan_from_resolved(
        args,
        paths=paths,
        units=units,
        flags=flags,
        legacy_role_sources=legacy_role_sources,
        plaintext_feishu_shadows=detect_plaintext_feishu_shadows(
            paths,
            options_monitor_env_file=args.options_monitor_env_file,
        ),
        plaintext_lynx_shadows=plaintext_lynx,
    )

    _mkdirs([paths.config_dir, paths.data_dir, paths.reports_dir, paths.systemd_dir, paths.launcher_path.parent])
    ownership_commands = _prepare_runtime_ownership(paths, run_user=args.run_user)

    writes: dict[str, str] = {str(paths.config_file): "verified_existing"}
    for target_path, content, mode, overwrite in pending_writes:
        writes[str(target_path)] = _write_text(
            target_path,
            content,
            mode=mode,
            overwrite=overwrite,
        )

    activation_requested = any(
        (
            args.enable_timer,
            args.enable_api_service,
            args.enable_quality_timer,
            getattr(args, "enable_sqlite_backup_timer", False),
            args.enable_holdings_event_listener,
        )
    )
    systemd_commands = [["systemctl", "daemon-reload"]]
    if activation_requested:
        systemd_commands.append(
            ["systemctl", "start", FEISHU_PREFLIGHT_SERVICE_NAME]
        )
    if args.enable_timer:
        systemd_commands.append([
            "systemctl",
            "enable",
            "--now",
            TIMER_NAME,
            EVENING_TIMER_NAME,
            CASH_FLOW_TIMER_NAME,
            RECEIPT_TIMER_NAME,
        ])
    if args.enable_api_service:
        systemd_commands.append(["systemctl", "enable", "--now", API_SERVICE_NAME])
    if args.enable_quality_timer:
        systemd_commands.append(["systemctl", "enable", "--now", QUALITY_TIMER_NAME])
    if getattr(args, "enable_sqlite_backup_timer", False):
        systemd_commands.append(
            ["systemctl", "enable", "--now", SQLITE_BACKUP_TIMER_NAME]
        )
    if args.enable_holdings_event_listener:
        systemd_commands.append(
            ["systemctl", "enable", "--now", HOLDINGS_EVENT_SERVICE_NAME]
        )
    for command in systemd_commands:
        subprocess.run(command, check=True)

    result["dry_run"] = False
    result["writes"] = writes
    result["runtime_ownership"] = ownership_commands
    result["systemd"]["feishu_credentials"]["capability"] = credential_capability
    result["systemd"]["feishu_credentials"]["presence"] = credential_presence
    result["systemd"]["feishu_credentials"]["preflight_run"] = (
        activation_requested
    )
    result["systemd"]["feishu_role_mapping"] = role_mapping
    result["legacy_feishu_role_sources"]["detected"] = legacy_role_sources
    result["next_steps"] = [
        "fill the explicit futu.profiles mappings and cash_flow.effects.cutover_date",
        f"systemctl start {FEISHU_PREFLIGHT_SERVICE_NAME}",
        f"systemctl status {TIMER_NAME} {EVENING_TIMER_NAME} {CASH_FLOW_TIMER_NAME} {RECEIPT_TIMER_NAME}",
        f"systemctl status {API_SERVICE_NAME}",
        f"systemctl status {QUALITY_TIMER_NAME}",
        f"systemctl status {SQLITE_BACKUP_TIMER_NAME}",
        f"systemctl status {HOLDINGS_EVENT_SERVICE_NAME}",
    ]
    return result

def _print_plan(payload: dict, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    mode = "dry-run" if payload.get("dry_run") else "applied"
    print(f"portfolio-management Linux install plan ({mode})")
    for key, value in payload.get("paths", {}).items():
        print(f"  {key}: {value}")
    systemd = payload.get("systemd", {})
    for name in ("morning", "evening", "cash_flow", "sqlite_backup"):
        job = systemd.get(name, {})
        print(f"  {name}: {job.get('on_calendar')} -> {job.get('service')}")
    credentials = systemd.get("feishu_credentials", {})
    capability = credentials.get("capability", {})
    if credentials:
        print(
            "  feishu credentials: "
            f"required={capability.get('required')}, "
            f"verified={capability.get('verified')}"
        )
    shadows = payload.get("plaintext_feishu_shadows", {}).get("detected", [])
    for shadow in shadows:
        print(
            "  plaintext Feishu shadow: "
            f"{shadow.get('location')}:{shadow.get('key')}"
        )
    lynx_shadows = payload.get("plaintext_lynx_shadows", {}).get("detected", [])
    for shadow in lynx_shadows:
        print(
            "  plaintext Lynx shadow: "
            f"{shadow.get('location')}:{shadow.get('key')}"
        )
    if payload.get("writes"):
        print("  writes:")
        for path, status in payload["writes"].items():
            print(f"    {path}: {status}")

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Install portfolio-management Linux systemd assets")
    parser.add_argument("--apply", action="store_true", help="write files; default is dry-run")
    parser.add_argument("--json", action="store_true", help="output JSON")
    parser.add_argument("--app-dir", default="/opt/portfolio-management/current", help="checked-out application directory")
    parser.add_argument("--config-dir", default="/etc/portfolio-management", help="configuration directory")
    parser.add_argument("--config-file", default=None, help="config YAML path; defaults to CONFIG_DIR/config.yaml")
    parser.add_argument("--env-file", default=None, help="systemd EnvironmentFile path")
    parser.add_argument(
        "--options-monitor-env-file",
        default=DEFAULT_OPTIONS_MONITOR_ENV_FILE,
        help=(
            "legacy options-monitor env file scanned for Feishu role key "
            "names only; no values are imported"
        ),
    )
    parser.add_argument("--data-dir", default="/var/lib/portfolio-management/.data", help="runtime state/cache directory")
    parser.add_argument("--reports-dir", default="/var/lib/portfolio-management/reports", help="report output directory")
    parser.add_argument("--systemd-dir", default="/etc/systemd/system", help="systemd unit directory")
    parser.add_argument("--python", default=None, help="Python interpreter for systemd job")
    parser.add_argument("--launcher", default="/usr/local/bin/pm", help="pm launcher path")
    parser.add_argument("--run-user", default=_default_user(), help="systemd User for the oneshot service")
    parser.add_argument(
        "--morning-on-calendar",
        "--on-calendar",
        dest="morning_on_calendar",
        default=DEFAULT_MORNING_ON_CALENDAR,
        help="systemd OnCalendar value for morning Futu sync and NAV",
    )
    parser.add_argument(
        "--evening-on-calendar",
        default=DEFAULT_EVENING_ON_CALENDAR,
        help="systemd OnCalendar value for evening Futu sync",
    )
    parser.add_argument(
        "--cash-flow-on-calendar",
        default=DEFAULT_CASH_FLOW_ON_CALENDAR,
        help="systemd OnCalendar value for the 15-minute Cash Flow scanner",
    )
    parser.add_argument(
        "--sqlite-backup-on-calendar",
        default=None,
        help=(
            "systemd OnCalendar value for the SQLite consistent recovery backup "
            f"(preserves existing installed timer or defaults to {DEFAULT_SQLITE_BACKUP_ON_CALENDAR!r})"
        ),
    )
    parser.add_argument(
        "--sqlite-backup-quiesce-mode",
        choices=["online", "maintenance"],
        default=None,
        help=(
            "quiesce mode passed to scheduled SQLite consistent recovery backups "
            "(preserves existing installed service or defaults to 'online')"
        ),
    )
    parser.add_argument(
        "--sqlite-backup-timeout",
        type=int,
        default=None,
        help=(
            "seconds to wait for host-quiesce.lock LOCK_EX during scheduled backup "
            f"(preserves existing installed service or defaults to {DEFAULT_SQLITE_BACKUP_TIMEOUT})"
        ),
    )
    parser.add_argument(
        "--overwrite-config",
        action="store_true",
        help="disabled safety flag; production config is never overwritten",
    )
    parser.add_argument("--enable-timer", action="store_true", help="run systemctl enable --now for all three timers")
    parser.add_argument(
        "--enable-api-service",
        action="store_true",
        help="enable and start the loopback-only portfolio HTTP API",
    )
    parser.add_argument(
        "--enable-quality-timer",
        action="store_true",
        help="enable the independent 15-minute quality artifact refresh timer",
    )
    parser.add_argument(
        "--enable-sqlite-backup-timer",
        action="store_true",
        help="enable the independent SQLite consistent recovery backup timer",
    )
    parser.add_argument(
        "--enable-lynx-api",
        action="store_true",
        help="load pm-lynx-api-token encrypted credential into portfolio-management-api.service",
    )
    parser.add_argument(
        "--include-lynx-secondary-token",
        action="store_true",
        help="also load pm-lynx-api-secondary-token during Lynx token rotation",
    )
    parser.add_argument(
        "--include-lynx-read-token",
        action="store_true",
        help="also load optional read-only pm-lynx-api-read-token credential",
    )
    parser.add_argument(
        "--include-lynx-read-secondary-token",
        action="store_true",
        help="also load optional pm-lynx-api-read-secondary-token credential",
    )
    parser.add_argument(
        "--quality-refresh-interval",
        default=DEFAULT_QUALITY_REFRESH_INTERVAL,
        help="systemd OnUnitActiveSec value for quality refresh",
    )
    parser.add_argument(
        "--receipt-dispatch-interval",
        default=DEFAULT_RECEIPT_DISPATCH_INTERVAL,
        help="systemd OnUnitActiveSec value for durable receipt retry",
    )
    parser.add_argument(
        "--enable-holdings-event-listener",
        action="store_true",
        help=(
            "enable the Feishu holdings long-connection service; requires a "
            "separately completed Feishu activation preflight"
        ),
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    payload = apply_install(args) if args.apply else build_plan(args)
    _print_plan(payload, as_json=bool(args.json))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
