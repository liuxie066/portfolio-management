"""Account discovery and multi-account read orchestration."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Optional

from src.storage.protocol import (
    iter_account_values,
    validate_account_sources_discovery,
)
from src.time_utils import bj_now_naive, remaining_timeout


def normalize_accounts(accounts: Any) -> Optional[List[str]]:
    if accounts is None:
        return None
    if isinstance(accounts, str):
        raw_items = accounts.split(",")
    elif isinstance(accounts, (list, tuple, set)):
        raw_items = list(accounts)
    else:
        raw_items = [accounts]

    normalized: List[str] = []
    seen = set()
    for item in raw_items:
        for account in iter_account_values(item):
            if account not in seen:
                seen.add(account)
                normalized.append(account)
    return normalized


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _round_money(value: float) -> float:
    return round(float(value or 0.0), 2)


def report_value_breakdown(report: Dict[str, Any]) -> Dict[str, float]:
    overview = report.get("overview") or {}
    total_value = _as_float(overview.get("total_value"), 0.0)

    cash_ratio = _as_float(overview.get("cash_ratio"), 0.0)
    stock_ratio = _as_float(overview.get("stock_ratio"), 0.0)
    fund_ratio = _as_float(overview.get("fund_ratio"), 0.0)

    nav = report.get("nav") or {}
    option_value = _as_float(overview.get("option_value"), 0.0)
    pending_value = _as_float(overview.get("pending_asset_value"), 0.0)
    if cash_ratio == 0 and stock_ratio == 0 and fund_ratio == 0 and total_value:
        cash_value = _as_float(nav.get("cash_value"), 0.0)
        # Persisted NAV compatibility field ``stock_value`` is the complete
        # non-cash value; ``fund_value`` is a subset of it.
        non_cash_value = _as_float(nav.get("stock_value"), 0.0)
        fund_value = _as_float(nav.get("fund_value"), 0.0)
        equity_value = non_cash_value - fund_value - option_value - pending_value
    else:
        cash_value = total_value * cash_ratio
        equity_value = total_value * stock_ratio
        fund_value = total_value * fund_ratio
        non_cash_value = equity_value + fund_value + option_value + pending_value

    return {
        "total_value": _round_money(total_value),
        "cash_value": _round_money(cash_value),
        "stock_value": _round_money(equity_value),
        "fund_value": _round_money(fund_value),
        "non_cash_value": _round_money(non_cash_value),
        **({"pending_asset_value": _round_money(pending_value)} if pending_value else {}),
    }


class AccountService:
    def __init__(
        self,
        *,
        storage: Any,
        default_account: Optional[str] = None,
        full_report_func: Optional[Callable[..., Dict[str, Any]]] = None,
    ):
        self.storage = storage
        self.default_account = default_account
        self.full_report_func = full_report_func

    def list_accounts(self, *, include_default: bool = True, deadline: float | None = None) -> Dict[str, Any]:
        accounts = set()
        sources: Dict[str, List[str]] = {}
        warnings: List[Dict[str, str]] = []

        def remember(source: str, account_values: Iterable[str]) -> None:
            if isinstance(account_values, (str, bytes, bytearray)):
                raise TypeError(
                    f"account_values for source {source!r} must be a collection of account strings, "
                    f"not {type(account_values).__name__}"
                )
            source_accounts = set()
            for account in account_values:
                if not account:
                    continue
                if not isinstance(account, str):
                    raise TypeError(
                        f"account entry for source {source!r} must be a string, "
                        f"got {type(account).__name__}"
                    )
                normalized = account.strip()
                if not normalized:
                    continue
                accounts.add(normalized)
                source_accounts.add(normalized)
            sources[source] = sorted(source_accounts)

        list_sources_fn = getattr(self.storage, "list_account_sources", None)
        if callable(list_sources_fn):
            remaining_timeout(deadline, float("inf"))
            discovery = list_sources_fn(deadline=deadline)
            remaining_timeout(deadline, float("inf"))
            try:
                validated_sources, validated_warnings = validate_account_sources_discovery(discovery)
            except ValueError as exc:
                error = str(exc)
                return {
                    "success": False,
                    "error_code": "PM_SERVICE_UNAVAILABLE",
                    "error": error,
                    "default_account": self.default_account,
                    "accounts": [],
                    "count": 0,
                    "sources": {},
                    "warnings": [{"source": "account_discovery", "error": error}],
                }
            for source_name, source_accounts in validated_sources.items():
                remember(source_name, source_accounts)
            warnings.extend(validated_warnings)
        else:
            self._discover_holdings_only(
                remember=remember,
                warnings=warnings,
                deadline=deadline,
            )

        remaining_timeout(deadline, float('inf'))
        if include_default and self.default_account:
            accounts.add(self.default_account)

        result = {
            "success": True,
            "default_account": self.default_account,
            "accounts": sorted(accounts),
            "count": len(accounts),
            "sources": sources,
        }
        if warnings:
            result["warnings"] = warnings
        return result

    def _discover_holdings_only(
        self,
        *,
        remember: Callable[[str, Iterable[str]], None],
        warnings: List[Dict[str, str]],
        deadline: float | None = None,
    ) -> None:
        """Minimal holdings-only discovery for storages without list_account_sources."""
        try:
            remaining_timeout(deadline, float('inf'))
            get_holdings_fn = getattr(self.storage, "get_holdings")
            if deadline is not None:
                holdings = get_holdings_fn(account=None, include_empty=True, deadline=deadline)
            else:
                try:
                    holdings = get_holdings_fn(account=None, include_empty=True)
                except TypeError:
                    holdings = get_holdings_fn(account=None)
            remaining_timeout(deadline, float('inf'))
            remember("holdings", (getattr(holding, "account", None) for holding in holdings or []))
        except Exception as e:
            if deadline is not None and isinstance(e, TimeoutError):
                raise
            warnings.append({"source": "holdings", "error": str(e)})

    def _filter_disabled_nav_accounts(
        self,
        accounts: set[str],
    ) -> tuple[list[str], list[Dict[str, Any]]]:
        """Exclude archived or nav_enabled=0 accounts registered in SQLite accounts table."""
        if getattr(self.storage, "backend_name", None) != "sqlite":
            return sorted(accounts), []
        accounts_repo = getattr(self.storage, "accounts", None)
        if accounts_repo is None or not callable(getattr(accounts_repo, "list_accounts", None)):
            return sorted(accounts), []
        registered = {
            str(row["account_id"]): row
            for row in accounts_repo.list_accounts(include_archived=True)
        }
        eligible: list[str] = []
        excluded: list[Dict[str, Any]] = []
        for acc_id in sorted(accounts):
            meta = registered.get(acc_id)
            if meta is not None and (meta.get("status") == "archived" or not bool(meta.get("nav_enabled", True))):
                excluded.append({
                    "account_id": acc_id,
                    "status": str(meta.get("status") or "active"),
                    "nav_enabled": bool(meta.get("nav_enabled", True)),
                    "reason": "archived" if meta.get("status") == "archived" else "nav_disabled",
                })
                continue
            eligible.append(acc_id)
        return eligible, excluded

    def list_nav_accounts(
        self,
        *,
        include_default: bool = False,
        strict_raw: bool = False,
        include_disabled: bool = False,
    ) -> Dict[str, Any]:
        """List accounts that should participate in daily NAV jobs.

        This is intentionally narrower than ``list_accounts``: trade history and
        old NAV rows should not cause a dormant account to be processed.  The NAV
        job follows current holdings because holdings are the source of today's
        valuation.
        """
        accounts = set()
        warnings = []

        if strict_raw:
            get_raw = getattr(self.storage, "get_raw_holdings", None)
            if not callable(get_raw):
                return {
                    "success": False,
                    "status": "holdings_source_unavailable",
                    "error": "storage does not support complete raw holdings discovery",
                    "accounts": [],
                    "source": "holdings_raw",
                }
            try:
                records = list(get_raw())
            except Exception as exc:
                return {
                    "success": False,
                    "status": "holdings_source_unavailable",
                    "error": str(exc) or exc.__class__.__name__,
                    "accounts": [],
                    "source": "holdings_raw",
                }
            for record in records:
                fields = record.raw_fields
                record_accounts = {
                    account
                    for account in iter_account_values(fields.get("account"))
                    if account
                }
                if not record_accounts:
                    continue
                raw_quantity = fields.get("quantity")
                try:
                    quantity = Decimal(str(raw_quantity).replace(",", "").strip())
                    quantity_valid = quantity.is_finite()
                except (InvalidOperation, AttributeError, TypeError, ValueError):
                    quantity_valid = False
                    quantity = Decimal("0")
                if not quantity_valid or quantity != 0:
                    accounts.update(record_accounts)
            if include_default and self.default_account:
                accounts.add(self.default_account)
            if include_disabled:
                eligible, excluded = sorted(accounts), []
            else:
                eligible, excluded = self._filter_disabled_nav_accounts(accounts)
            result = {
                "success": True,
                "default_account": self.default_account,
                "accounts": eligible,
                "count": len(eligible),
                "source": "holdings_raw",
            }
            if excluded:
                result["excluded_accounts"] = excluded
            return result

        try:
            get_holdings_fn = getattr(self.storage, "get_holdings")
            try:
                holdings = get_holdings_fn(account=None, include_empty=True)
            except TypeError:
                holdings = get_holdings_fn(account=None)
            for holding in holdings or []:
                account = getattr(holding, "account", None)
                if not account:
                    continue
                try:
                    quantity = float(getattr(holding, "quantity", 0) or 0)
                except (TypeError, ValueError):
                    quantity = 0.0
                if abs(quantity) > 1e-12:
                    accounts.add(account)
        except Exception as e:
            warnings.append({"source": "holdings", "error": str(e)})

        if include_default and self.default_account:
            accounts.add(self.default_account)

        if include_disabled:
            eligible, excluded = sorted(accounts), []
        else:
            eligible, excluded = self._filter_disabled_nav_accounts(accounts)
        result = {
            "success": True,
            "default_account": self.default_account,
            "accounts": eligible,
            "count": len(eligible),
            "source": "holdings",
        }
        if excluded:
            result["excluded_accounts"] = excluded
        if warnings:
            result["warnings"] = warnings
        return result

    def multi_account_overview(
        self,
        *,
        accounts: Any = None,
        price_timeout: int = 30,
        include_details: bool = False,
    ) -> Dict[str, Any]:
        if self.full_report_func is None:
            return {"success": False, "error": "full_report_func is required"}

        try:
            target_accounts = normalize_accounts(accounts)
            discovery = None
            if target_accounts is None:
                discovery = self.list_accounts(include_default=True)
                if not discovery.get("success"):
                    return discovery
                target_accounts = discovery.get("accounts") or []

            items = []
            errors = []
            summary_values = {
                "total_value": 0.0,
                "cash_value": 0.0,
                "stock_value": 0.0,
                "fund_value": 0.0,
                "non_cash_value": 0.0,
            }

            for account in target_accounts:
                report = self.full_report_func(account=account, price_timeout=price_timeout)
                if not report.get("success"):
                    error = {
                        "account": account,
                        "error": report.get("error") or report.get("message") or "unknown error",
                    }
                    errors.append(error)
                    items.append({"account": account, "success": False, **error})
                    continue

                values = report_value_breakdown(report)
                for key in summary_values:
                    summary_values[key] += values[key]

                item = {
                    "account": account,
                    "success": True,
                    **values,
                    "overview": report.get("overview") or {},
                    "nav": report.get("nav"),
                    "returns": report.get("returns") or {},
                }
                if include_details:
                    item["report"] = report
                items.append(item)

            successful_count = sum(1 for item in items if item.get("success"))
            failed_count = len(errors)
            total_value = summary_values["total_value"]
            summary = {key: _round_money(value) for key, value in summary_values.items()}
            summary.update({
                "cash_ratio": summary["cash_value"] / total_value if total_value > 0 else 0,
                "stock_ratio": summary["stock_value"] / total_value if total_value > 0 else 0,
                "fund_ratio": summary["fund_value"] / total_value if total_value > 0 else 0,
            })

            if not target_accounts:
                status = "empty"
                success = True
            elif successful_count == 0:
                status = "failed"
                success = False
            elif failed_count:
                status = "partial"
                success = True
            else:
                status = "ok"
                success = True

            result = {
                "success": success,
                "status": status,
                "generated_at": bj_now_naive().isoformat(),
                "default_account": self.default_account,
                "accounts": target_accounts,
                "account_count": len(target_accounts),
                "successful_count": successful_count,
                "failed_count": failed_count,
                "summary": summary,
                "items": items,
            }
            if discovery is not None:
                result["discovery"] = discovery
            if errors:
                result["errors"] = errors
                if not success:
                    result["error"] = "; ".join(
                        f"{item['account']}: {item['error']}" for item in errors
                    )
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}
