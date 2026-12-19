"""Lightweight Web configuration loader (PyYAML + os.environ only; zero heavy imports)."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Any, Mapping

import yaml

from .network import NetworkPolicy

CONFIG_FILE_ENV = "PORTFOLIO_CONFIG_FILE"

DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_PORT = 8767
DEFAULT_ALLOWED_CIDRS: tuple[str, ...] = ("127.0.0.1/32", "::1/128")
DEFAULT_STATE_DIR = Path("/var/lib/portfolio-management-web")
DEFAULT_SESSION_TTL_SECONDS = 43200
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 900
DEFAULT_RATE_LIMIT_MAX_FAILURES = 10
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 300

ACCOUNT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_ALLOWED_WEB_KEYS = frozenset({
    "listen_host",
    "port",
    "allowed_cidrs",
    "state_dir",
    "session_ttl_seconds",
    "visible_accounts",
    "default_account",
    "login_rate_limit",
})
_ALLOWED_RATE_LIMIT_KEYS = frozenset({
    "window_seconds",
    "max_failures",
    "cooldown_seconds",
})
_FORBIDDEN_SECRET_KEYS = frozenset({
    "password",
    "passwords",
    "secret",
    "app_secret",
    "token",
    "signing_key",
})


@dataclass(frozen=True)
class RateLimitConfig:
    window_seconds: int = DEFAULT_RATE_LIMIT_WINDOW_SECONDS
    max_failures: int = DEFAULT_RATE_LIMIT_MAX_FAILURES
    cooldown_seconds: int = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS


@dataclass(frozen=True)
class WebSettings:
    network: NetworkPolicy
    port: int
    state_dir: Path
    auth_db_path: Path
    data_dir: Path
    sqlite_db_path: Path
    effects_db_path: Path
    session_ttl_seconds: int
    visible_accounts: tuple[str, ...]
    default_account: str
    rate_limit: RateLimitConfig


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _parse_positive_int(raw: object, *, key: str, minimum: int = 1, maximum: int | None = None) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{key} 必须为整数，不能为布尔值")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and re.fullmatch(r"[0-9]+", raw.strip()):
        value = int(raw.strip())
    else:
        raise ValueError(f"{key} 必须为正整数")
    if value < minimum or (maximum is not None and value > maximum):
        bound = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
        raise ValueError(f"{key} 超出允许范围 ({bound})")
    return value


def _resolve_path(raw: str | Path, *, repo_root: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = repo_root / path
    return path


def _load_yaml_config(config_path: Path | None, *, env: Mapping[str, str], repo_root: Path) -> dict[str, Any]:
    explicit = False
    if config_path is not None:
        target = Path(config_path).expanduser()
        explicit = True
    elif env.get(CONFIG_FILE_ENV):
        target = Path(env[CONFIG_FILE_ENV]).expanduser()
        explicit = True
    else:
        target = repo_root / "config.yaml"

    if not target.exists():
        if explicit:
            raise FileNotFoundError(f"配置文件不存在: {target}")
        return {}

    raw_text = target.read_text(encoding="utf-8")
    loaded = yaml.safe_load(raw_text)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError("配置文件根节点必须是映射对象")
    return loaded


def _validate_web_mapping(web_section: Any) -> dict[str, Any]:
    if web_section is None:
        return {}
    if not isinstance(web_section, dict):
        raise ValueError("web 配置节必须是映射对象")
    for key in web_section:
        if not isinstance(key, str):
            raise ValueError("web 配置键必须是字符串")
        if "." in key:
            raise ValueError(f"web 配置严禁使用平铺点号键: {key}")
        if key.lower() in _FORBIDDEN_SECRET_KEYS:
            raise ValueError(f"web 配置严禁包含凭据字段: {key}")
        if key not in _ALLOWED_WEB_KEYS:
            raise ValueError(f"未知的 web 配置键: {key}")
    return web_section


def _parse_allowed_cidrs(raw_env: str | None, yaml_value: Any) -> list[str]:
    if raw_env is not None:
        stripped = raw_env.strip()
        if stripped == "":
            return []
        parts = [part.strip() for part in stripped.split(",")]
        if any(not part for part in parts):
            raise ValueError("PM_WEB_ALLOWED_CIDRS 包含空条目")
        return parts
    if yaml_value is None:
        return list(DEFAULT_ALLOWED_CIDRS)
    if not isinstance(yaml_value, list):
        raise ValueError("web.allowed_cidrs 必须为 CIDR 字符串数组")
    return yaml_value


def _parse_rate_limit(raw: Any) -> RateLimitConfig:
    if raw is None:
        return RateLimitConfig()
    if not isinstance(raw, dict):
        raise ValueError("web.login_rate_limit 必须是映射对象")
    for key in raw:
        if not isinstance(key, str) or key not in _ALLOWED_RATE_LIMIT_KEYS:
            raise ValueError(f"未知的 web.login_rate_limit 配置键: {key}")
    return RateLimitConfig(
        window_seconds=_parse_positive_int(
            raw.get("window_seconds", DEFAULT_RATE_LIMIT_WINDOW_SECONDS),
            key="web.login_rate_limit.window_seconds",
            minimum=1,
        ),
        max_failures=_parse_positive_int(
            raw.get("max_failures", DEFAULT_RATE_LIMIT_MAX_FAILURES),
            key="web.login_rate_limit.max_failures",
            minimum=1,
        ),
        cooldown_seconds=_parse_positive_int(
            raw.get("cooldown_seconds", DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS),
            key="web.login_rate_limit.cooldown_seconds",
            minimum=1,
        ),
    )


def _parse_accounts(web_section: Mapping[str, Any]) -> tuple[tuple[str, ...], str]:
    raw_visible = web_section.get("visible_accounts")
    raw_default = web_section.get("default_account")

    if raw_visible is None:
        visible: tuple[str, ...] = ()
    else:
        if not isinstance(raw_visible, list):
            raise ValueError("web.visible_accounts 必须为字符串数组")
        seen: set[str] = set()
        normalized: list[str] = []
        for item in raw_visible:
            if not isinstance(item, str) or not ACCOUNT_SLUG_RE.fullmatch(item):
                raise ValueError(f"web.visible_accounts 包含非法账户标识: {item!r}")
            if item in seen:
                raise ValueError(f"web.visible_accounts 包含重复账户: {item}")
            seen.add(item)
            normalized.append(item)
        visible = tuple(normalized)

    if raw_default is None or raw_default == "":
        default_account = visible[0] if visible else ""
    else:
        if not isinstance(raw_default, str) or not ACCOUNT_SLUG_RE.fullmatch(raw_default):
            raise ValueError(f"web.default_account 格式非法: {raw_default!r}")
        if raw_default not in visible:
            raise ValueError("web.default_account 必须存在于 web.visible_accounts 中")
        default_account = raw_default

    return visible, default_account


def _nested_get(data: Mapping[str, Any], *keys: str) -> Any:
    current: Any = data
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def load_web_settings(
    config_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> WebSettings:
    """Load and fail-closed validate WebSettings from YAML and non-secret env vars."""
    env = os.environ if environ is None else environ
    root = _default_repo_root() if repo_root is None else Path(repo_root)
    config_data = _load_yaml_config(config_path, env=env, repo_root=root)
    web_section = _validate_web_mapping(config_data.get("web"))

    listen_host_raw = env.get("PM_WEB_LISTEN_HOST")
    if listen_host_raw is None or listen_host_raw == "":
        listen_host_raw = web_section.get("listen_host", DEFAULT_LISTEN_HOST)

    port_raw = env.get("PM_WEB_PORT")
    if port_raw is None or port_raw == "":
        port_raw = web_section.get("port", DEFAULT_PORT)
    port = _parse_positive_int(port_raw, key="web.port", minimum=1, maximum=65535)

    allowed_cidrs = _parse_allowed_cidrs(
        env.get("PM_WEB_ALLOWED_CIDRS"),
        web_section.get("allowed_cidrs"),
    )
    network = NetworkPolicy(listen_host=listen_host_raw, allowed_cidrs=allowed_cidrs)

    session_ttl_seconds = _parse_positive_int(
        web_section.get("session_ttl_seconds", DEFAULT_SESSION_TTL_SECONDS),
        key="web.session_ttl_seconds",
        minimum=60,
        maximum=86400 * 30,
    )
    rate_limit = _parse_rate_limit(web_section.get("login_rate_limit"))
    visible_accounts, default_account = _parse_accounts(web_section)

    data_dir_raw = env.get("PM_DATA_DIR")
    if not data_dir_raw:
        data_dir_raw = _nested_get(config_data, "data", "dir")
    data_dir = _resolve_path(data_dir_raw, repo_root=root) if data_dir_raw else (root / ".data")

    sqlite_raw = env.get("PM_SQLITE_DB_PATH")
    if not sqlite_raw:
        sqlite_raw = _nested_get(config_data, "storage", "sqlite", "path")
    sqlite_db_path = (
        _resolve_path(sqlite_raw, repo_root=root)
        if sqlite_raw
        else (data_dir / "portfolio.sqlite3")
    )

    effects_raw = env.get("PM_CASH_FLOW_EFFECTS_DB_PATH")
    if not effects_raw:
        effects_raw = _nested_get(config_data, "cash_flow", "effects", "db_path")
    effects_db_path = (
        _resolve_path(effects_raw, repo_root=root)
        if effects_raw
        else (data_dir / "cash_flow_effects.sqlite3")
    )

    state_dir_raw = env.get("PM_WEB_STATE_DIR")
    if not state_dir_raw:
        state_dir_raw = web_section.get("state_dir")
    state_dir = _resolve_path(state_dir_raw, repo_root=root) if state_dir_raw else DEFAULT_STATE_DIR

    resolved_state = state_dir.resolve(strict=False)
    resolved_data = data_dir.resolve(strict=False)
    if resolved_state == resolved_data or resolved_data in resolved_state.parents:
        raise ValueError("web.state_dir 不得等于或位于业务数据目录 data_dir 内部")

    auth_db_path = state_dir / "auth" / "auth.sqlite3"
    return WebSettings(
        network=network,
        port=port,
        state_dir=state_dir,
        auth_db_path=auth_db_path,
        data_dir=data_dir,
        sqlite_db_path=sqlite_db_path,
        effects_db_path=effects_db_path,
        session_ttl_seconds=session_ttl_seconds,
        visible_accounts=visible_accounts,
        default_account=default_account,
        rate_limit=rate_limit,
    )
