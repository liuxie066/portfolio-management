"""Configured business NAV/parity scope; historical storage remains independent."""
from typing import Any

from src import config
from src.app.account_service import normalize_accounts


def nav_accounts() -> list[str]:
    raw = config.get('nav.accounts', ['lx', 'sy'])
    if not isinstance(raw, (str, list, tuple)):
        raise ValueError('nav.accounts must be a non-empty account list')
    accounts = normalize_accounts(raw)
    if not accounts:
        raise ValueError('nav.accounts must be a non-empty account list')
    return accounts


def resolve_nav_accounts(accounts: Any = None, *, account: Any = None) -> list[str]:
    allowed = nav_accounts()
    for value in (accounts, account):
        if value is not None:
            requested = normalize_accounts(value)
            if not requested or set(requested) - set(allowed):
                raise ValueError(f'account selection must be within nav.accounts={allowed}')
    if accounts is not None and account is not None:
        raise ValueError('specify either account or accounts, not both')
    return normalize_accounts(accounts if accounts is not None else account) or allowed
