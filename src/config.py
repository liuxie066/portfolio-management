"""
统一配置管理

优先级：环境变量 > config.yaml > 默认值
"""
import logging
import ipaddress
import json
import os
import hashlib
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

import yaml

from src.configuration.feishu_credentials import (
    AGENT_APP_SECRET_CREDENTIAL,
    LISTENER_APP_SECRET_CREDENTIAL,
    LYNX_API_READ_SECONDARY_TOKEN_CREDENTIAL,
    LYNX_API_READ_TOKEN_CREDENTIAL,
    LYNX_API_SECONDARY_TOKEN_CREDENTIAL,
    LYNX_API_TOKEN_CREDENTIAL,
    QUALITY_READ_TOKEN_CREDENTIAL,
    FeishuCredentialConfigError,
    keychain_backend_enabled,
    read_keychain_credential,
    read_systemd_credential,
    secure_feishu_credentials_required,
)
from src.feishu.contracts import parse_table_ref

# 项目根目录（config.yaml 所在目录）
_PROJECT_ROOT = Path(__file__).parent.parent
_CONFIG_FILE = _PROJECT_ROOT / "config.yaml"
CONFIG_FILE_ENV = "PORTFOLIO_CONFIG_FILE"

# 模块级缓存，避免重复读文件
_cached_config: Optional[dict] = None

_TRUE_VALUES = {"1", "true", "yes", "y", "on"}
_FALSE_VALUES = {"0", "false", "no", "n", "off"}

ENV_MAP = {
    "account": "PORTFOLIO_ACCOUNT",
    "data.dir": "PM_DATA_DIR",
    "storage.backend": "PM_STORAGE_BACKEND",
    "storage.sqlite.path": "PM_SQLITE_DB_PATH",
    "notifications.feishu.enabled": "PM_FEISHU_NOTIFICATIONS_ENABLED",
    "cash_flow.effects.cutover_date": "PM_CASH_FLOW_EFFECTS_CUTOVER_DATE",
    "cash_flow.effects.db_path": "PM_CASH_FLOW_EFFECTS_DB_PATH",
    "service.host": "PORTFOLIO_SERVICE_HOST",
    "service.port": "PORTFOLIO_SERVICE_PORT",
    "service.url": "PORTFOLIO_SERVICE_URL",
    "service.lynx_api.enabled": "PM_LYNX_API_ENABLED",
    "service.lynx_api.bind_host": "PM_LYNX_API_BIND_HOST",
    "service.lynx_api.bind_port": "PM_LYNX_API_BIND_PORT",
    "service.lynx_api.allowed_cidrs": "PM_LYNX_API_ALLOWED_CIDRS",
    "service.lynx_api.token": "PM_LYNX_API_TOKEN",
    "service.lynx_api.secondary_token": "PM_LYNX_API_SECONDARY_TOKEN",
    "service.lynx_api.read_token": "PM_LYNX_API_READ_TOKEN",
    "service.lynx_api.read_secondary_token": "PM_LYNX_API_READ_SECONDARY_TOKEN",
    "service.backup_quiesce.enabled": "PM_BACKUP_ONLINE_QUIESCE_ENABLED",
    "quality.read_token": "PM_QUALITY_READ_TOKEN",
    "quality.instance_id": "PM_QUALITY_INSTANCE_ID",
    "quality.accounts": "PM_QUALITY_ACCOUNTS",
    "quality.onboarded": "PM_QUALITY_ONBOARDED",
    "nav.disable_runtime_validation": "PORTFOLIO_NAV_DISABLE_RUNTIME_VALIDATION",
    "report.account_label": "PM_REPORT_ACCOUNT_LABEL",
    "report.reports_dir": "PM_REPORTS_DIR",
    "report.publish_root": "PM_PUBLISH_ROOT",
    "report.sync_futu_cash_mmf": "PM_SYNC_FUTU_CASH_MMF",
    "report.sync_futu_dry_run": "PM_SYNC_FUTU_DRY_RUN",
    "report.disable_nav_runtime_validation": "PM_DISABLE_NAV_RUNTIME_VALIDATION",
    "futu.opend.host": "FUTU_OPEND_HOST",
    "futu.opend.port": "FUTU_OPEND_PORT",
    "futu.trd_env": "FUTU_TRD_ENV",
    "futu.acc_id": "FUTU_ACC_ID",
    "futu.trd_market": "FUTU_TRD_MARKET",
    "futu.cash_currency": "FUTU_CASH_CURRENCY",
    "feishu.app_token": "FEISHU_APP_TOKEN",
    "feishu.agent.app_id": "FEISHU_AGENT_APP_ID",
    "feishu.agent.app_secret": "FEISHU_AGENT_APP_SECRET",
    "feishu.agent.open_id": "FEISHU_AGENT_OPEN_ID",
    "feishu.listener.app_id": "FEISHU_LISTENER_APP_ID",
    "feishu.listener.app_secret": "FEISHU_LISTENER_APP_SECRET",
    "feishu.bitable.app_id": "FEISHU_BITABLE_APP_ID",
    "feishu.bitable.app_secret": "FEISHU_BITABLE_APP_SECRET",
    "feishu.conversation.app_id": "FEISHU_CONVERSATION_APP_ID",
    "feishu.conversation.app_secret": "FEISHU_CONVERSATION_APP_SECRET",
    "feishu.conversation.open_id": "FEISHU_CONVERSATION_OPEN_ID",
    "feishu.app_id": "FEISHU_APP_ID",
    "feishu.app_secret": "FEISHU_APP_SECRET",
    "feishu.user_token": "FEISHU_USER_TOKEN",
    "feishu.connect_timeout": "FEISHU_CONNECT_TIMEOUT",
    "feishu.read_timeout": "FEISHU_READ_TIMEOUT",
    "feishu.receipt.app_id": "FEISHU_RECEIPT_APP_ID",
    "feishu.receipt.app_secret": "FEISHU_RECEIPT_APP_SECRET",
    "feishu.receipt.open_id": "FEISHU_RECEIPT_OPEN_ID",
    "feishu.tables.holdings": "FEISHU_TABLE_HOLDINGS",
    "feishu.tables.transactions": "FEISHU_TABLE_TRANSACTIONS",
    "feishu.tables.nav_history": "FEISHU_TABLE_NAV_HISTORY",
    "feishu.tables.cash_flow": "FEISHU_TABLE_CASH_FLOW",
    "feishu.tables.holdings_snapshot": "FEISHU_TABLE_HOLDINGS_SNAPSHOT",
    "feishu.tables.compensation_tasks": "FEISHU_TABLE_COMPENSATION_TASKS",
    "feishu.tables.schema_version": "FEISHU_TABLE_SCHEMA_VERSION",
    "finnhub_api_key": "FINNHUB_API_KEY",
}

ENV_FALLBACKS = {
    "feishu.receipt.app_id": ("OM_FEISHU_BOT_APP_ID",),
    "feishu.receipt.app_secret": ("OM_FEISHU_BOT_APP_SECRET",),
    "feishu.receipt.open_id": ("OM_FEISHU_BOT_USER_OPEN_ID",),
}

CANONICAL_CONFIG_ALIASES = {
    "feishu.agent.app_id": ("feishu.app_id",),
    "feishu.agent.app_secret": ("feishu.app_secret",),
    "feishu.agent.open_id": (),
    "feishu.listener.app_id": (),
    "feishu.listener.app_secret": (),
}

FEISHU_SECRET_CREDENTIALS = {
    "feishu.agent.app_secret": AGENT_APP_SECRET_CREDENTIAL,
    "feishu.listener.app_secret": LISTENER_APP_SECRET_CREDENTIAL,
}

LYNX_TOKEN_CREDENTIALS = {
    "service.lynx_api.token": LYNX_API_TOKEN_CREDENTIAL,
    "service.lynx_api.secondary_token": LYNX_API_SECONDARY_TOKEN_CREDENTIAL,
    "service.lynx_api.read_token": LYNX_API_READ_TOKEN_CREDENTIAL,
    "service.lynx_api.read_secondary_token": LYNX_API_READ_SECONDARY_TOKEN_CREDENTIAL,
}
_OPTIONAL_LYNX_TOKEN_KEYS = frozenset({
    "service.lynx_api.secondary_token",
    "service.lynx_api.read_token",
    "service.lynx_api.read_secondary_token",
})

AMBIGUOUS_LEGACY_ROLE_KEYS = {
    "feishu.agent.app_id": (
        "feishu.bitable.app_id",
        "feishu.conversation.app_id",
        "feishu.receipt.app_id",
    ),
    "feishu.agent.app_secret": (
        "feishu.bitable.app_secret",
        "feishu.conversation.app_secret",
        "feishu.receipt.app_secret",
    ),
    "feishu.agent.open_id": (
        "feishu.conversation.open_id",
        "feishu.receipt.open_id",
    ),
    "feishu.listener.app_id": (
        "feishu.bitable.app_id",
        "feishu.conversation.app_id",
        "feishu.receipt.app_id",
    ),
    "feishu.listener.app_secret": (
        "feishu.bitable.app_secret",
        "feishu.conversation.app_secret",
        "feishu.receipt.app_secret",
    ),
}

_CANONICAL_FOR_ALIAS = {
    alias: canonical
    for canonical, aliases in CANONICAL_CONFIG_ALIASES.items()
    for alias in aliases
}

OPERATOR_CONFIG_KEYS = (
    "account",
    "data.dir",
    "storage.backend",
    "storage.sqlite.path",
    "notifications.feishu.enabled",
    "cash_flow.effects.cutover_date",
    "cash_flow.effects.db_path",
    "service.host",
    "service.port",
    "service.url",
    "service.lynx_api.enabled",
    "service.lynx_api.bind_host",
    "service.lynx_api.bind_port",
    "quality.read_token",
    "quality.instance_id",
    "quality.accounts",
    "quality.onboarded",
    "report.reports_dir",
    "report.publish_root",
    "report.sync_futu_cash_mmf",
    "futu.opend.host",
    "futu.opend.port",
    "futu.profiles",
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.agent.open_id",
    "feishu.listener.app_id",
    "feishu.listener.app_secret",
    "feishu.user_token",
    "feishu.app_token",
    "feishu.connect_timeout",
    "feishu.read_timeout",
    "feishu.tables.holdings",
    "feishu.tables.nav_history",
    "feishu.tables.cash_flow",
    "feishu.tables.holdings_snapshot",
    "feishu.tables.transactions",
    "finnhub_api_key",
)

REQUIRED_DAILY_JOB_KEYS = (
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.tables.holdings",
    "feishu.tables.nav_history",
    "feishu.tables.cash_flow",
    "feishu.tables.holdings_snapshot",
)

REQUIRED_AGENT_MESSAGE_KEYS = (
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.agent.open_id",
)

REQUIRED_LISTENER_KEYS = (
    "feishu.listener.app_id",
    "feishu.listener.app_secret",
)

_STRICT_FEISHU_CREDENTIAL_KEYS = frozenset(
    (*REQUIRED_AGENT_MESSAGE_KEYS, *REQUIRED_LISTENER_KEYS)
)

SECRET_KEYS = {
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.agent.open_id",
    "feishu.listener.app_id",
    "feishu.listener.app_secret",
    "feishu.bitable.app_id",
    "feishu.bitable.app_secret",
    "feishu.conversation.app_id",
    "feishu.conversation.app_secret",
    "feishu.conversation.open_id",
    "feishu.app_id",
    "feishu.app_secret",
    "feishu.user_token",
    "feishu.receipt.app_id",
    "feishu.receipt.app_secret",
    "feishu.receipt.open_id",
    "finnhub_api_key",
    "quality.read_token",
    "service.lynx_api.token",
    "service.lynx_api.secondary_token",
    "service.lynx_api.read_token",
    "service.lynx_api.read_secondary_token",
}

NON_DISCLOSABLE_KEYS = {
    "futu.profiles",
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.agent.open_id",
    "feishu.listener.app_id",
    "feishu.listener.app_secret",
    "feishu.bitable.app_id",
    "feishu.bitable.app_secret",
    "feishu.conversation.app_id",
    "feishu.conversation.app_secret",
    "feishu.conversation.open_id",
    "feishu.app_id",
    "feishu.app_secret",
    "feishu.user_token",
    "feishu.receipt.app_id",
    "feishu.receipt.app_secret",
    "feishu.receipt.open_id",
    "quality.read_token",
    "service.lynx_api.token",
    "service.lynx_api.secondary_token",
    "service.lynx_api.read_token",
    "service.lynx_api.read_secondary_token",
}

OPERATOR_DEFAULTS: Dict[str, Any] = {
    "account": "default",
    "data.dir": str(_PROJECT_ROOT / ".data"),
    "storage.backend": "feishu",
    "storage.sqlite.path": "",
    "notifications.feishu.enabled": True,
    "service.host": "127.0.0.1",
    "service.port": 8765,
    "service.url": "",
    "service.lynx_api.enabled": False,
    "quality.instance_id": "portfolio-management-local",
    "quality.accounts": [],
    "quality.onboarded": False,
    "report.reports_dir": "reports",
    "report.publish_root": "../prototypes",
    "report.sync_futu_cash_mmf": False,
    "futu.opend.host": "127.0.0.1",
    "futu.opend.port": 11111,
    "futu.profiles": {},
    "feishu.connect_timeout": 5.0,
    "feishu.read_timeout": 30.0,
}


def get_config_file() -> Path:
    """Return the active config file path.

    Linux deployments should set ``PORTFOLIO_CONFIG_FILE`` to keep secrets out
    of the checkout. Tests may still monkeypatch ``_CONFIG_FILE`` directly.
    """
    configured = os.environ.get(CONFIG_FILE_ENV)
    if configured:
        return Path(configured).expanduser()
    return _CONFIG_FILE


def _load_structured_config(config_file: Path) -> dict:
    suffix = config_file.suffix.lower()
    with open(config_file, "r", encoding="utf-8") as f:
        if suffix == ".json":
            loaded = json.load(f)
        else:
            loaded = yaml.safe_load(f)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError("top-level config must be a mapping")
    return loaded


def _load_config_file() -> dict:
    """从 config.yaml 加载配置"""
    global _cached_config
    if _cached_config is not None:
        return _cached_config

    config_file = get_config_file()
    if config_file.exists():
        try:
            _cached_config = _load_structured_config(config_file)
        except (json.JSONDecodeError, yaml.YAMLError, ValueError, IOError) as e:
            logging.getLogger(__name__).warning("[配置] 加载 %s 失败: %s", config_file, type(e).__name__)
            _cached_config = {}
    else:
        _cached_config = {}

    return _cached_config


def reload_config():
    """强制重新加载配置（测试用）"""
    global _cached_config
    _cached_config = None
    return _load_config_file()


def _get_from_file(key: str, default=None) -> tuple[Any, bool]:
    cfg = _load_config_file()
    parts = key.split(".")
    node: Any = cfg
    for part in parts:
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return default, False
    return (default, True) if node == "" else (node, True)


def _has_file_key(key: str) -> bool:
    node: Any = _load_config_file()
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _direct_candidates(
    key: str,
    *,
    default=None,
    legacy: bool = False,
) -> list[tuple[Any, str]]:
    candidates: list[tuple[Any, str]] = []
    env_key = ENV_MAP.get(key)
    if env_key:
        value = os.environ.get(env_key)
        if value not in (None, ""):
            prefix = "legacy-env" if legacy else "env"
            candidates.append((value, f"{prefix}:{env_key}"))
    for fallback_env_key in ENV_FALLBACKS.get(key, ()):
        value = os.environ.get(fallback_env_key)
        if value not in (None, ""):
            candidates.append((value, f"legacy-env:{fallback_env_key}"))

    file_value, found = _get_from_file(key, default)
    if found and file_value not in (None, ""):
        prefix = "legacy-file" if legacy else "file"
        candidates.append((file_value, f"{prefix}:{get_config_file()}"))
    return candidates


def _plaintext_shadow_sources(canonical_key: str) -> list[str]:
    sources: list[str] = []
    keys = (
        canonical_key,
        *CANONICAL_CONFIG_ALIASES.get(canonical_key, ()),
        *AMBIGUOUS_LEGACY_ROLE_KEYS.get(canonical_key, ()),
    )
    for key in keys:
        for env_key in (ENV_MAP.get(key), *ENV_FALLBACKS.get(key, ())):
            if env_key and env_key in os.environ:
                sources.append(f"environment:{env_key}")
        if _has_file_key(key):
            sources.append(f"config:{key}")
    return sorted(set(sources))


def _legacy_role_candidates(canonical_key: str) -> list[tuple[Any, str]]:
    candidates: list[tuple[Any, str]] = []
    for legacy_key in AMBIGUOUS_LEGACY_ROLE_KEYS.get(canonical_key, ()):
        for env_key in (
            ENV_MAP.get(legacy_key),
            *ENV_FALLBACKS.get(legacy_key, ()),
        ):
            if not env_key:
                continue
            value = os.environ.get(env_key)
            if value not in (None, ""):
                candidates.append((value, f"legacy-env:{env_key}"))
        file_value, found = _get_from_file(legacy_key)
        if found and file_value not in (None, ""):
            candidates.append(
                (file_value, f"legacy-config:{legacy_key}")
            )
    return candidates


def _configured_sources(key: str) -> list[str]:
    sources: list[str] = []
    for env_key in (ENV_MAP.get(key), *ENV_FALLBACKS.get(key, ())):
        if env_key and env_key in os.environ:
            sources.append(f"environment:{env_key}")
    if _has_file_key(key):
        sources.append(f"config:{key}")
    return sorted(set(sources))


def _resolve_canonical_non_secret(key: str, default=None) -> tuple[Any, str]:
    canonical_candidates = _direct_candidates(key, default=default)
    safe_legacy_candidates = [
        candidate
        for alias in CANONICAL_CONFIG_ALIASES.get(key, ())
        for candidate in _direct_candidates(alias, default=default, legacy=True)
    ]
    selectable_candidates = [*canonical_candidates, *safe_legacy_candidates]
    if selectable_candidates:
        selected_value, selected_source = selectable_candidates[0]
        if any(
            str(value) != str(selected_value)
            for value, _ in selectable_candidates[1:]
        ):
            raise FeishuCredentialConfigError(
                "conflicting_role_configuration",
                key,
            )
        return selected_value, selected_source
    if _legacy_role_candidates(key):
        raise FeishuCredentialConfigError(
            "ambiguous_legacy_role_configuration",
            key,
        )
    return default, "default"


def _resolve_canonical_secret(
    key: str,
    default=None,
    *,
    secure_override: Optional[bool] = None,
) -> tuple[Any, str]:
    credential_name = FEISHU_SECRET_CREDENTIALS[key]
    if keychain_backend_enabled():
        if _plaintext_shadow_sources(key):
            raise FeishuCredentialConfigError("insecure_secret_source", key)
        credential = read_keychain_credential(key=key, credential_name=credential_name)
        return credential, f"credential:keychain:{credential_name}"
    secure_required = (
        secure_feishu_credentials_required()
        if secure_override is None
        else bool(secure_override)
    )
    credential, found = read_systemd_credential(
        key=key,
        credential_name=credential_name,
    )
    if found:
        return credential, f"credential:{credential_name}"

    if secure_required:
        code = (
            "insecure_secret_source"
            if _plaintext_shadow_sources(key)
            else "missing_secure_credential"
        )
        raise FeishuCredentialConfigError(code, key)

    canonical_candidates = _direct_candidates(key, default=default)
    safe_legacy_candidates = [
        candidate
        for alias in CANONICAL_CONFIG_ALIASES.get(key, ())
        for candidate in _direct_candidates(alias, default=default, legacy=True)
    ]
    plaintext_candidates = [*canonical_candidates, *safe_legacy_candidates]
    if len(plaintext_candidates) > 1:
        raise FeishuCredentialConfigError(
            "ambiguous_plaintext_secret_sources",
            key,
        )
    if plaintext_candidates:
        return plaintext_candidates[0]
    if _legacy_role_candidates(key):
        raise FeishuCredentialConfigError(
            "ambiguous_legacy_role_configuration",
            key,
        )
    return default, "default"


def _resolve_with_source(
    key: str,
    default=None,
    *,
    secure_override: Optional[bool] = None,
) -> tuple[Any, str]:
    canonical_key = _CANONICAL_FOR_ALIAS.get(key, key)
    if canonical_key in FEISHU_SECRET_CREDENTIALS:
        return _resolve_canonical_secret(
            canonical_key,
            default,
            secure_override=secure_override,
        )
    if canonical_key == "quality.read_token" and keychain_backend_enabled():
        if _plaintext_shadow_sources(canonical_key):
            raise FeishuCredentialConfigError("insecure_secret_source", canonical_key)
        credential = read_keychain_credential(
            key=canonical_key,
            credential_name=QUALITY_READ_TOKEN_CREDENTIAL,
        )
        return credential, f"credential:keychain:{QUALITY_READ_TOKEN_CREDENTIAL}"
    if canonical_key in LYNX_TOKEN_CREDENTIALS:
        cred_name = LYNX_TOKEN_CREDENTIALS[canonical_key]
        if keychain_backend_enabled():
            if _plaintext_shadow_sources(canonical_key):
                raise FeishuCredentialConfigError("insecure_secret_source", canonical_key)
            try:
                credential = read_keychain_credential(
                    key=canonical_key,
                    credential_name=cred_name,
                )
                return credential, f"credential:keychain:{cred_name}"
            except FeishuCredentialConfigError as exc:
                if canonical_key in _OPTIONAL_LYNX_TOKEN_KEYS and exc.code == "keychain_unavailable":
                    return default, "default"
                raise
        credential, found = read_systemd_credential(
            key=canonical_key,
            credential_name=cred_name,
        )
        if found:
            return credential, f"credential:{cred_name}"
        candidates = _direct_candidates(canonical_key, default=default)
        if candidates:
            return candidates[0]
        return default, "default"
    if canonical_key in CANONICAL_CONFIG_ALIASES:
        return _resolve_canonical_non_secret(canonical_key, default)

    candidates = _direct_candidates(key, default=default)
    if candidates:
        return candidates[0]
    return default, "default"


def get_with_source(key: str, default=None) -> tuple[Any, str]:
    return _resolve_with_source(key, default)


def get(key: str, default=None):
    """获取配置值（支持点号分隔的嵌套 key）

    Args:
        key: 配置键名，支持 'feishu.app_token' 等嵌套路径
        default: 默认值

    Returns:
        配置值
    """
    value, _source = get_with_source(key, default)
    return value


def get_futu_profile(account: str) -> Dict[str, Any]:
    """Return one explicit PM-account -> OpenD profile mapping.

    Cash effects and scheduled stock synchronization share this mapping.  No
    environment-based account switching or default-profile fallback is allowed.
    """
    profiles = get("futu.profiles", {})
    if not isinstance(profiles, dict):
        raise ValueError("futu.profiles must be a mapping keyed by PM account")
    raw = profiles.get(str(account))
    if not isinstance(raw, dict):
        raise ValueError(f"missing futu.profiles mapping for account={account}")
    required = ("host", "port", "acc_id", "trd_env", "trd_market")
    missing = [key for key in required if raw.get(key) in (None, "")]
    if missing:
        raise ValueError(
            f"incomplete futu.profiles.{account}: missing {', '.join(missing)}"
        )
    profile = {
        "host": str(raw["host"]).strip(),
        "port": int(raw["port"]),
        "acc_id": int(raw["acc_id"]),
        "trd_env": str(raw["trd_env"]).upper(),
        "trd_market": str(raw["trd_market"]).upper(),
    }
    if not profile["host"]:
        raise ValueError(f"futu.profiles.{account}.host must be explicit")
    if profile["port"] <= 0:
        raise ValueError(f"futu.profiles.{account}.port must be positive")
    if profile["acc_id"] <= 0:
        raise ValueError(f"futu.profiles.{account}.acc_id must be positive")
    return profile


def _futu_profile_fingerprint(profile: Dict[str, Any]) -> str:
    canonical = json.dumps(
        {
            "host": profile["host"],
            "port": profile["port"],
            "acc_id": profile["acc_id"],
            "trd_env": profile["trd_env"],
            "trd_market": profile["trd_market"],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _redact_value(key: str, value: Any) -> Any:
    if value in (None, ""):
        return value
    if key == "futu.profiles":
        return sorted(str(account) for account in value) if isinstance(value, dict) else "***"
    if key in SECRET_KEYS:
        text = str(value)
        if len(text) <= 6:
            return "***"
        return f"{text[:3]}...{text[-3:]}"
    return value


def _source_warnings(key: str, source: str) -> list[Dict[str, Any]]:
    canonical_key = _CANONICAL_FOR_ALIAS.get(key, key)
    warnings: list[Dict[str, Any]] = []
    if (
        canonical_key in CANONICAL_CONFIG_ALIASES
        and canonical_key not in FEISHU_SECRET_CREDENTIALS
    ):
        canonical_candidates = _direct_candidates(canonical_key)
        legacy_candidates = [
            candidate
            for alias in CANONICAL_CONFIG_ALIASES[canonical_key]
            for candidate in _direct_candidates(alias, legacy=True)
        ]
        if canonical_candidates and legacy_candidates:
            warnings.append(
                {
                    "key": canonical_key,
                    "warning": "redundant_legacy_configuration",
                    "sources": sorted(
                        {candidate_source for _, candidate_source in legacy_candidates}
                    ),
                }
            )
        role_shadows = _legacy_role_candidates(canonical_key)
        if source != "default" and role_shadows:
            warnings.append(
                {
                    "key": canonical_key,
                    "warning": "legacy_role_shadow_detected",
                    "sources": sorted(
                        {candidate_source for _, candidate_source in role_shadows}
                    ),
                }
            )
    if canonical_key not in FEISHU_SECRET_CREDENTIALS:
        if canonical_key == "feishu.user_token":
            user_token_sources = _configured_sources(canonical_key)
            if user_token_sources:
                warnings.append(
                    {
                        "key": canonical_key,
                        "warning": "insecure_identity_override",
                        "sources": user_token_sources,
                    }
                )
        return warnings
    if source.startswith("credential:"):
        shadows = _plaintext_shadow_sources(canonical_key)
        if shadows:
            warnings.append(
                {
                    "key": canonical_key,
                    "warning": "plaintext_shadow_detected",
                    "sources": shadows,
                }
            )
        return warnings
    if source != "default":
        warnings.append(
            {
                "key": canonical_key,
                "warning": "plaintext_secret_source",
                "source": source,
            }
        )
        role_shadows = _legacy_role_candidates(canonical_key)
        if role_shadows:
            warnings.append(
                {
                    "key": canonical_key,
                    "warning": "legacy_role_shadow_detected",
                    "sources": sorted(
                        {candidate_source for _, candidate_source in role_shadows}
                    ),
                }
            )
    return warnings


def inspect_config(*, keys: Optional[Iterable[str]] = None, redact: bool = True) -> Dict[str, Any]:
    """Return operator-facing effective configuration with source metadata."""
    selected_keys = tuple(keys or OPERATOR_CONFIG_KEYS)
    values: Dict[str, Dict[str, Any]] = {}
    issues: list[Dict[str, Any]] = []
    warnings: list[Dict[str, Any]] = []

    try:
        effective_backend = get_storage_backend()
        backend_error: Optional[str] = None
    except ValueError as exc:
        effective_backend = "feishu"
        backend_error = str(exc)

    for key in selected_keys:
        if key == "storage.backend" and backend_error is not None:
            issues.append(
                {
                    "key": "storage.backend",
                    "error": backend_error,
                    "env": ENV_MAP.get("storage.backend"),
                }
            )
            values[key] = {
                "value": None,
                "source": "error",
                "env": ENV_MAP.get(key),
                "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                "set": False,
                "error": backend_error,
            }
            continue
        effective_default = (
            effective_backend == "feishu"
            if key == "notifications.feishu.enabled"
            else OPERATOR_DEFAULTS.get(key)
        )
        try:
            value, source = get_with_source(key, effective_default)
        except FeishuCredentialConfigError as exc:
            issues.append(exc.as_issue())
            values[key] = {
                "value": None,
                "source": "error",
                "env": ENV_MAP.get(key),
                "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                "set": False,
                "error": exc.code,
            }
            continue
        if key == "notifications.feishu.enabled":
            try:
                value = feishu_notifications_enabled(backend=effective_backend)
            except ValueError as exc:
                issues.append(
                    {
                        "key": "notifications.feishu.enabled",
                        "error": str(exc),
                        "env": ENV_MAP.get("notifications.feishu.enabled"),
                    }
                )
                values[key] = {
                    "value": None,
                    "source": "error",
                    "env": ENV_MAP.get(key),
                    "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                    "set": False,
                    "error": str(exc),
                }
                continue
        elif key == "storage.backend":
            value = effective_backend
        warnings.extend(_source_warnings(key, source))
        must_redact = redact or key in NON_DISCLOSABLE_KEYS
        displayed = (
            "***" if value else value
        ) if source.startswith("credential:keychain:") else (
            _redact_value(key, value) if must_redact else value
        )
        values[key] = {
            "value": displayed,
            "source": source,
            "env": ENV_MAP.get(key),
            "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
            "set": source != "default" and value not in (None, ""),
        }
    return {
        "success": not issues,
        "config_file": str(get_config_file()),
        "config_format": get_config_file().suffix.lower().lstrip(".") or "yaml",
        "config_file_exists": get_config_file().exists(),
        "config_file_env": CONFIG_FILE_ENV,
        "values": values,
        "issues": issues,
        "warnings": warnings,
    }


_ALLOWED_LYNX_IPV4_NETWORKS = (
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),
)
_ALLOWED_LYNX_IPV6_NETWORKS = (
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fc00::/7"),
)


def is_non_blank_str(value: Any) -> bool:
    """Return True only when value is a string with non-whitespace characters."""
    return isinstance(value, str) and bool(value.strip())


def _has_non_blank_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(str(value).strip())


def _is_allowed_lynx_bind_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in network for network in _ALLOWED_LYNX_IPV4_NETWORKS)
    return any(ip in network for network in _ALLOWED_LYNX_IPV6_NETWORKS)


def _parse_strict_port(raw: Any) -> Optional[int]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        port = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        try:
            port = int(text)
        except ValueError:
            return None
    else:
        return None
    return port if 1 <= port <= 65535 else None


def _safe_repr(value: Any, *, max_len: int = 80) -> str:
    try:
        rendered = repr(value)
    except ValueError:
        return "<unrepresentable value>"
    if len(rendered) > max_len:
        return f"{rendered[:max_len]}..."
    return rendered


def validate_deploy_config(
    *,
    require_futu: bool = False,
    require_quality: bool = False,
    require_secure_feishu: bool = False,
) -> Dict[str, Any]:
    """Validate configuration by storage backend, notifications, listener, and optional features."""
    issues = []
    warnings = []

    try:
        storage_backend = get_storage_backend()
    except ValueError as exc:
        issues.append(
            {
                "key": "storage.backend",
                "error": str(exc),
                "env": ENV_MAP.get("storage.backend"),
            }
        )
        storage_backend = "feishu"

    _, notifications_explicit = _notifications_explicitly_configured()
    notifications_valid = True
    try:
        notifications_enabled = feishu_notifications_enabled(backend=storage_backend)
    except ValueError as exc:
        issues.append(
            {
                "key": "notifications.feishu.enabled",
                "error": str(exc),
                "env": ENV_MAP.get("notifications.feishu.enabled"),
            }
        )
        notifications_enabled = False
        notifications_valid = False
    feishu_storage_active = storage_backend == "feishu"

    try:
        environment_secure_mode = secure_feishu_credentials_required()
        secure_mode_valid = True
    except FeishuCredentialConfigError as exc:
        issues.append(exc.as_issue())
        environment_secure_mode = True
        secure_mode_valid = False
    effective_secure_mode = bool(require_secure_feishu or environment_secure_mode)

    def resolved(key: str, default=None):
        try:
            value, source = _resolve_with_source(
                key,
                default,
                secure_override=effective_secure_mode,
            )
        except FeishuCredentialConfigError as exc:
            if not any(item.get("key") == exc.key for item in issues):
                issues.append(exc.as_issue())
            return default
        warnings.extend(_source_warnings(key, source))
        return value

    def require_key(
        key: str,
        *,
        error: str = "missing required value",
        strict_str: bool = False,
    ) -> None:
        if key not in required_keys:
            required_keys.append(key)
        value = resolved(key)
        valid = is_non_blank_str(value) if strict_str else _has_non_blank_value(value)
        if not valid and not any(
            item.get("key") == key for item in issues
        ):
            issues.append(
                {
                    "key": key,
                    "error": error,
                    "env": ENV_MAP.get(key),
                }
            )

    required_keys: list[str] = []
    sqlite_diagnostics: dict[str, Any] = {}
    if feishu_storage_active:
        for key in REQUIRED_DAILY_JOB_KEYS:
            require_key(key, strict_str=key in _STRICT_FEISHU_CREDENTIAL_KEYS)
        if notifications_explicit and notifications_enabled:
            for key in REQUIRED_AGENT_MESSAGE_KEYS:
                require_key(key, strict_str=True)
    else:
        raw_sqlite_path = get("storage.sqlite.path")
        sqlite_path_valid = True
        if raw_sqlite_path not in (None, ""):
            path_text = str(raw_sqlite_path).strip()
            if not path_text or "\x00" in path_text:
                sqlite_path_valid = False
                issues.append(
                    {
                        "key": "storage.sqlite.path",
                        "error": "invalid SQLite database path",
                        "env": ENV_MAP.get("storage.sqlite.path"),
                    }
                )
        if sqlite_path_valid:
            sqlite_path = get_sqlite_db_path()
            sqlite_diagnostics["sqlite_db_path"] = str(sqlite_path)
            sqlite_diagnostics["sqlite_db_exists"] = sqlite_path.exists()
            if sqlite_path.exists():
                if sqlite_path.is_dir():
                    issues.append(
                        {
                            "key": "storage.sqlite.path",
                            "error": f"SQLite database path is a directory: {sqlite_path}",
                            "env": ENV_MAP.get("storage.sqlite.path"),
                        }
                    )
                else:
                    try:
                        from src.storage.sqlite.migrations import verify_schema_readonly

                        verified = verify_schema_readonly(sqlite_path)
                        sqlite_diagnostics["sqlite_schema_version"] = verified["schema_version"]
                        sqlite_diagnostics["sqlite_write_seq"] = verified["write_seq"]
                    except Exception as exc:
                        issues.append(
                            {
                                "key": "storage.sqlite.path",
                                "error": f"SQLite database verification failed: {exc}",
                                "env": ENV_MAP.get("storage.sqlite.path"),
                            }
                        )
        if notifications_enabled:
            for key in REQUIRED_AGENT_MESSAGE_KEYS:
                require_key(key, strict_str=True)

    if require_secure_feishu:
        secure_required: list[str] = []
        if feishu_storage_active:
            secure_required.extend(("feishu.agent.app_id", "feishu.agent.app_secret"))
            if notifications_enabled:
                secure_required.append("feishu.agent.open_id")
            secure_required.extend(REQUIRED_LISTENER_KEYS)
        elif notifications_enabled:
            secure_required.extend(REQUIRED_AGENT_MESSAGE_KEYS)
        for key in secure_required:
            value = resolved(key)
            if not is_non_blank_str(value) and not any(
                item.get("key") == key for item in issues
            ):
                issues.append(
                    {
                        "key": key,
                        "error": "missing required value",
                        "env": ENV_MAP.get(key),
                    }
                )

    if feishu_storage_active:
        app_token = resolved("feishu.app_token")
        for key in (
            "feishu.tables.holdings",
            "feishu.tables.nav_history",
            "feishu.tables.cash_flow",
            "feishu.tables.holdings_snapshot",
        ):
            value = resolved(key)
            if not _has_non_blank_value(value):
                continue
            try:
                parse_table_ref(
                    value,
                    default_app_token=app_token,
                    table_name=key.removeprefix("feishu.tables."),
                )
            except ValueError as exc:
                issues.append({
                    "key": key,
                    "error": str(exc),
                    "env": ENV_MAP.get(key),
                })

    if get_bool("service.lynx_api.enabled", False):
        raw_bind_host = get("service.lynx_api.bind_host")
        host_text = str(raw_bind_host).strip() if raw_bind_host is not None else ""
        if not host_text:
            issues.append(
                {
                    "key": "service.lynx_api.bind_host",
                    "error": "missing required private bind_host when service.lynx_api.enabled is true",
                    "env": ENV_MAP.get("service.lynx_api.bind_host"),
                }
            )
        else:
            try:
                parsed_ip = ipaddress.ip_address(host_text)
            except ValueError:
                issues.append(
                    {
                        "key": "service.lynx_api.bind_host",
                        "error": f"service.lynx_api.bind_host must be a valid private or loopback IP address: {host_text!r}",
                        "env": ENV_MAP.get("service.lynx_api.bind_host"),
                    }
                )
            else:
                if not _is_allowed_lynx_bind_ip(parsed_ip):
                    issues.append(
                        {
                            "key": "service.lynx_api.bind_host",
                            "error": f"service.lynx_api.bind_host must be a non-wildcard private, Tailscale, or loopback IP: {host_text!r}",
                            "env": ENV_MAP.get("service.lynx_api.bind_host"),
                        }
                    )

        raw_bind_port = get("service.lynx_api.bind_port")
        if raw_bind_port not in (None, ""):
            if _parse_strict_port(raw_bind_port) is None:
                issues.append(
                    {
                        "key": "service.lynx_api.bind_port",
                        "error": f"service.lynx_api.bind_port must be an integer between 1 and 65535: {_safe_repr(raw_bind_port)}",
                        "env": ENV_MAP.get("service.lynx_api.bind_port"),
                    }
                )

        allowed_cidrs = get("service.lynx_api.allowed_cidrs")
        if allowed_cidrs is not None:
            if isinstance(allowed_cidrs, str):
                parsed_cidr_entries = [part.strip() for part in allowed_cidrs.split(",") if part.strip()]
            elif isinstance(allowed_cidrs, list):
                parsed_cidr_entries = allowed_cidrs
            else:
                parsed_cidr_entries = []
            if not parsed_cidr_entries:
                issues.append(
                    {
                        "key": "service.lynx_api.allowed_cidrs",
                        "error": "service.lynx_api.allowed_cidrs must be a non-empty list of CIDR strings",
                        "env": ENV_MAP.get("service.lynx_api.allowed_cidrs"),
                    }
                )
            else:
                for raw_cidr in parsed_cidr_entries:
                    try:
                        ipaddress.ip_network(str(raw_cidr).strip(), strict=False)
                    except ValueError:
                        issues.append(
                            {
                                "key": "service.lynx_api.allowed_cidrs",
                                "error": f"invalid CIDR entry: {raw_cidr!r}",
                                "env": ENV_MAP.get("service.lynx_api.allowed_cidrs"),
                            }
                        )

    if require_futu:
        profiles = get("futu.profiles")
        if not isinstance(profiles, dict) or not profiles:
            issues.append({
                "key": "futu.profiles",
                "error": "missing explicit PM account -> Futu OpenD profiles",
                "env": None,
            })
        else:
            for account in sorted(profiles):
                try:
                    get_futu_profile(str(account))
                except (TypeError, ValueError) as exc:
                    issues.append({
                        "key": f"futu.profiles.{account}",
                        "error": str(exc),
                        "env": None,
                    })
        if notifications_enabled:
            for key in REQUIRED_AGENT_MESSAGE_KEYS:
                if not is_non_blank_str(resolved(key)) and not any(
                    item.get("key") == key for item in issues
                ):
                    issues.append({"key": key, "error": "missing Futu sync receipt config", "env": ENV_MAP.get(key)})
        try:
            __import__("futu")
        except Exception:
            try:
                __import__("moomoo")
            except Exception:
                warnings.append({"key": "futu.sdk", "warning": "futu/moomoo SDK is not importable; Futu sync will fail unless installed"})
        mapping_result = validate_futu_account_mappings(get_quality_accounts())
        issues.extend(
            {
                "key": f"futu.profiles.{item['account']}",
                "error": item["error"],
                "env": None,
            }
            for item in mapping_result["issues"]
        )

    if effective_secure_mode:
        user_token_sources = _configured_sources("feishu.user_token")
        if user_token_sources:
            issues.append(
                {
                    "key": "feishu.user_token",
                    "error": "insecure_identity_override",
                    "sources": user_token_sources,
                }
            )

    if require_quality:
        if not is_non_blank_str(resolved("quality.read_token")):
            issues.append({
                "key": "quality.read_token",
                "error": "missing quality read token",
                "env": ENV_MAP.get("quality.read_token"),
            })
        if not resolved("quality.accounts"):
            issues.append({
                "key": "quality.accounts",
                "error": "at least one quality account is required",
                "env": ENV_MAP.get("quality.accounts"),
            })

    return {
        "success": not issues,
        "config_file": str(get_config_file()),
        "config_format": get_config_file().suffix.lower().lstrip(".") or "yaml",
        "config_file_exists": get_config_file().exists(),
        "storage_backend": storage_backend,
        **sqlite_diagnostics,
        "notifications_feishu_enabled": notifications_enabled if notifications_valid else None,
        "issues": issues,
        "warnings": warnings,
        "required_keys": required_keys,
        "secure_feishu_required": bool(
            effective_secure_mode
        ),
        "secure_feishu_mode_valid": secure_mode_valid,
    }


def get_futu_account_settings(account: str) -> Dict[str, Any]:
    """Return quality evidence settings from the canonical Futu profile."""
    normalized = str(account or "").strip().lower()
    if not normalized or not normalized.replace("_", "").replace("-", "").isalnum():
        raise ValueError("invalid portfolio account label")
    profile = get_futu_profile(normalized)
    acc_id = int(profile["acc_id"])
    if acc_id <= 0:
        raise ValueError(f"futu.profiles.{normalized}.acc_id must be positive")
    trd_env = str(profile["trd_env"]).upper()
    if trd_env != "REAL":
        raise ValueError(f"futu.profiles.{normalized}.trd_env must be REAL")
    trd_market = str(profile["trd_market"]).upper()
    if not trd_market:
        raise ValueError(f"futu.profiles.{normalized}.trd_market must be explicit")
    account_fingerprint = (
        f"sha256:{hashlib.sha256(str(acc_id).encode()).hexdigest()}"
    )
    return {
        "account": normalized,
        "acc_id": acc_id,
        "account_fingerprint": account_fingerprint,
        "profile_fingerprint": _futu_profile_fingerprint(profile),
        "host": profile["host"],
        "port": profile["port"],
        "trd_env": trd_env,
        "trd_market": trd_market,
    }


def validate_futu_account_mappings(accounts: Iterable[str]) -> Dict[str, Any]:
    issues = []
    mappings = []
    seen: Dict[int, str] = {}
    for account in accounts:
        try:
            settings = get_futu_account_settings(account)
        except ValueError as exc:
            issues.append({"account": str(account).lower(), "error": str(exc)})
            continue
        acc_id = settings["acc_id"]
        if acc_id in seen:
            issues.append({
                "account": settings["account"],
                "error": f"acc_id duplicates account {seen[acc_id]}",
            })
        else:
            seen[acc_id] = settings["account"]
        mappings.append({
            key: value
            for key, value in settings.items()
            if key != "acc_id"
        })
    return {
        "success": not issues,
        "mappings": mappings,
        "issues": issues,
    }


def get_bool(key: str, default: bool = False) -> bool:
    """获取布尔配置值，支持 env/config 中常见字符串表示。"""
    value = get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0

    normalized = str(value).strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES or normalized == "":
        return False
    return default


def get_int(key: str, default: Optional[int] = None) -> Optional[int]:
    """获取整数配置值；缺失或无法解析时返回 default。"""
    value = get(key)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def get_float(key: str, default: Optional[float] = None) -> Optional[float]:
    """获取浮点配置值；缺失、非有限或非正数时返回 default。"""
    value = get(key)
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed <= 0 or parsed != parsed or parsed in (float("inf"), float("-inf")):
        return default
    return parsed


# ========== 常用配置的便捷访问 ==========

def get_account() -> str:
    """获取默认账户标识"""
    return get("account", "default")


def get_quality_accounts() -> list[str]:
    value = get("quality.accounts")
    if isinstance(value, str):
        raw = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw = value
    else:
        raw = []
    accounts = [
        str(item or "").strip().lower()
        for item in raw
        if str(item or "").strip()
    ]
    return list(dict.fromkeys(accounts)) or [get_account().strip().lower()]


def get_initial_value() -> float:
    """获取初始账户净值（净值=1 时的总资产）"""
    val = get("initial_value")
    return float(val) if val is not None else 0.0


def get_start_year() -> int:
    """获取收益统计起始年份"""
    return get_int("start_year", 2024) or 2024


def get_data_dir() -> Path:
    """获取数据目录（.data/）"""
    configured = get("data.dir")
    data_dir = Path(configured).expanduser() if configured else (_PROJECT_ROOT / ".data")
    if not data_dir.is_absolute():
        data_dir = _PROJECT_ROOT / data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_service_host() -> str:
    """获取本地 HTTP 服务监听地址。"""
    return str(get("service.host", "127.0.0.1"))


def get_service_port() -> int:
    """获取本地 HTTP 服务端口。"""
    return get_int("service.port", 8765) or 8765


def get_service_url() -> str:
    """获取本地 HTTP 服务 URL。"""
    configured = get("service.url")
    if configured:
        return str(configured).rstrip("/")
    return f"http://{get_service_host()}:{get_service_port()}"


DEFAULT_LYNX_ALLOWED_CIDRS: tuple[str, ...] = (
    "127.0.0.1/32",
    "::1/128",
    "100.64.0.0/10",
)


def get_lynx_api_enabled() -> bool:
    """Return whether the optional private-network Lynx API listener is enabled."""
    return get_bool("service.lynx_api.enabled", False)


def get_lynx_api_bind_host() -> Optional[str]:
    """Return the configured Lynx API bind host IP, or None if unset."""
    raw = get("service.lynx_api.bind_host")
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def get_lynx_api_bind_port() -> int:
    """Return the configured Lynx API bind port (default 8766)."""
    raw = get("service.lynx_api.bind_port")
    if raw in (None, ""):
        return 8766
    parsed = _parse_strict_port(raw)
    if parsed is None:
        raise ValueError(
            f"service.lynx_api.bind_port must be an integer between 1 and 65535: {_safe_repr(raw)}"
        )
    return parsed


def get_lynx_api_allowed_cidrs() -> list[str]:
    """Return validated CIDR allowlist for /api/lynx/v1/* (defaults to loopback + Tailscale CGNAT)."""
    raw = get("service.lynx_api.allowed_cidrs")
    if raw is None:
        return list(DEFAULT_LYNX_ALLOWED_CIDRS)
    if isinstance(raw, str):
        entries = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        entries = [str(item).strip() for item in raw if str(item or "").strip()]
    else:
        raise ValueError("service.lynx_api.allowed_cidrs must be a non-empty list of CIDR strings")
    if not entries:
        raise ValueError("service.lynx_api.allowed_cidrs must be a non-empty list of CIDR strings")
    validated: list[str] = []
    for entry in entries:
        ipaddress.ip_network(entry, strict=False)
        validated.append(entry)
    return validated


def get_backup_online_quiesce_enabled() -> bool:
    """Return whether online backup quiesce via loopback API is enabled."""
    return get_bool("service.backup_quiesce.enabled", False)


def get_feishu_table_ref(table_name: str) -> tuple[str, str]:
    """Resolve one configured Base table without creating a network client."""

    resolved_name = str(table_name or "").strip()
    if not resolved_name:
        raise ValueError("Feishu table name is required")
    app_token, table_id = parse_table_ref(
        get(f"feishu.tables.{resolved_name}"),
        default_app_token=get("feishu.app_token"),
        table_name=resolved_name,
    )
    assert app_token is not None
    return app_token, table_id


def _raw_file_value(key: str) -> tuple[Any, bool]:
    """Return the exact node stored in config.yaml without collapsing empty strings."""
    node: Any = _load_config_file()
    for part in key.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None, False
    return node, True


def normalize_storage_backend(raw: Any) -> str:
    """Validate and normalize an explicit storage.backend value ('feishu' or 'sqlite')."""
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"unsupported storage.backend: {raw!r}")
    normalized = str(raw).strip().lower()
    if normalized not in {"feishu", "sqlite"}:
        raise ValueError(f"unsupported storage.backend: {raw!r}")
    return normalized


def get_storage_backend() -> str:
    """Return the validated storage backend ('feishu' or 'sqlite').

    Unset or empty-string env overrides fall back to config.yaml and then
    default to ``'feishu'``. Whitespace-only overrides are rejected fail-closed
    so they can never silently downgrade ``storage.backend: sqlite`` to Feishu.
    """
    env_raw = os.environ.get(ENV_MAP["storage.backend"])
    if env_raw is not None and env_raw != "":
        return normalize_storage_backend(env_raw)
    file_raw, found = _raw_file_value("storage.backend")
    if found and file_raw is not None and file_raw != "":
        return normalize_storage_backend(file_raw)
    return "feishu"


def get_sqlite_db_path() -> Path:
    """Return the configured SQLite primary database path without creating it."""
    configured, _ = _resolve_with_source("storage.sqlite.path", None)
    if configured not in (None, ""):
        path = Path(str(configured)).expanduser()
        if not path.is_absolute():
            path = _PROJECT_ROOT / path
        return path
    configured_dir, _ = _resolve_with_source("data.dir", None)
    data_dir = Path(str(configured_dir)).expanduser() if configured_dir else (_PROJECT_ROOT / ".data")
    if not data_dir.is_absolute():
        data_dir = _PROJECT_ROOT / data_dir
    return data_dir / "portfolio.sqlite3"


def _notifications_explicitly_configured() -> tuple[Any, bool]:
    env_raw = os.environ.get(ENV_MAP["notifications.feishu.enabled"])
    if env_raw is not None and env_raw != "":
        return env_raw, True
    file_raw, found = _raw_file_value("notifications.feishu.enabled")
    if found and file_raw is not None and file_raw != "":
        return file_raw, True
    return None, False


def parse_strict_bool(raw: Any, *, key: str = "notifications.feishu.enabled") -> bool:
    """Parse an explicit boolean setting strictly; reject typos and unsupported types."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
    raise ValueError(
        f"invalid boolean value for {key}: {_safe_repr(raw)} "
        "(expected true/false/1/0/yes/no/on/off)"
    )


def feishu_notifications_enabled(*, backend: Optional[str] = None) -> bool:
    """Return whether Feishu message notifications are enabled.

    Defaults to ``True`` under ``storage.backend='feishu'`` for backward
    compatibility, and ``False`` under ``storage.backend='sqlite'`` unless
    explicitly enabled via ``notifications.feishu.enabled``. Explicit invalid
    values fail closed with ``ValueError`` instead of falling back to defaults.
    """
    active_backend = backend or get_storage_backend()
    raw, explicit = _notifications_explicitly_configured()
    if not explicit:
        return active_backend == "feishu"
    return parse_strict_bool(raw, key="notifications.feishu.enabled")
