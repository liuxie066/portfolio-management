"""SQLite primary storage engine, migrations, and consistent recovery utilities."""
from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "BackupQuiesceError": (".backup", "BackupQuiesceError"),
    "MANIFEST_VERSION": (".backup", "MANIFEST_VERSION"),
    "RecoveryVerificationError": (".backup", "RecoveryVerificationError"),
    "backup_consistent_recovery": (".backup", "backup_consistent_recovery"),
    "export_readonly": (".backup", "export_readonly"),
    "init_sqlite_storage": (".backup", "init_sqlite_storage"),
    "restore_consistent_recovery": (".backup", "restore_consistent_recovery"),
    "NumericDomainError": (".connection", "NumericDomainError"),
    "SqliteConnectionManager": (".connection", "SqliteConnectionManager"),
    "canonical_decimal_text": (".connection", "canonical_decimal_text"),
    "is_cash_like_holding": (".connection", "is_cash_like_holding"),
    "parse_strict_decimal": (".connection", "parse_strict_decimal"),
    "utc_now_iso": (".connection", "utc_now_iso"),
    "validate_cash_amount": (".connection", "validate_cash_amount"),
    "validate_contract_multiplier": (".connection", "validate_contract_multiplier"),
    "validate_holding_quantity": (".connection", "validate_holding_quantity"),
    "validate_price_or_cost": (".connection", "validate_price_or_cost"),
    "MIGRATIONS": (".migrations", "MIGRATIONS"),
    "apply_migrations": (".migrations", "apply_migrations"),
    "bump_write_seq": (".migrations", "bump_write_seq"),
    "get_write_seq": (".migrations", "get_write_seq"),
    "verify_schema_readonly": (".migrations", "verify_schema_readonly"),
    "SCHEMA_TABLES": (".schema", "SCHEMA_TABLES"),
    "SCHEMA_VERSION": (".schema", "SCHEMA_VERSION"),
    "V1_SCHEMA_DDL": (".schema", "V1_SCHEMA_DDL"),
    "SqliteStorage": (".storage", "SqliteStorage"),
}

__all__ = sorted(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
