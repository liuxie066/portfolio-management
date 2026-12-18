"""Multi-account daily NAV job orchestration."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Callable, Dict, Optional

from src.app.account_service import AccountService, normalize_accounts
from src.app.business_calendar_service import BusinessCalendarService
from src.app.nav_account_scope import nav_accounts, resolve_nav_accounts
from src.app.nav_finality import NavWriteContext, evaluate_nav_finality
from src.app.run_quote_pool import RunQuotePool


def _coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


class DailyNavJobService:
    """Run daily NAV recording for one or many accounts through one path."""

    def __init__(
        self,
        *,
        storage: Any,
        portfolio: Any,
        default_account: Optional[str] = None,
        read_service_factory: Optional[Callable[..., Any]] = None,
        calendar: Optional[BusinessCalendarService] = None,
        account_runner_factory: Optional[Callable[[str], Any]] = None,
        holdings_preflight: Any = None,
        valuation_evidence_store: Any = None,
        option_close_now_utc: Any = None,
        option_close_fetcher: Any = None,
    ):
        self.storage = storage
        self.portfolio = portfolio
        self.option_close_now_utc = option_close_now_utc
        self.option_close_fetcher = option_close_fetcher
        self.default_account = default_account
        self.read_service_factory = read_service_factory
        self.calendar = calendar or BusinessCalendarService.from_config()
        self.account_runner_factory = account_runner_factory
        self._holdings_preflight_instance = holdings_preflight
        self._valuation_evidence_store_instance = valuation_evidence_store

    def _valuation_evidence_store(self) -> Any:
        if self._valuation_evidence_store_instance is None:
            from src.app.nav_valuation_evidence_service import (
                NavValuationEvidenceStore,
            )

            self._valuation_evidence_store_instance = NavValuationEvidenceStore()
        return self._valuation_evidence_store_instance

    def _holdings_preflight(self) -> Any:
        if self._holdings_preflight_instance is None:
            from src.app import HoldingsNavPreflightService

            self._holdings_preflight_instance = HoldingsNavPreflightService(
                storage=self.storage
            )
        return self._holdings_preflight_instance

    def _read_service(self, account: str) -> Any:
        if self.read_service_factory is not None:
            return self.read_service_factory(
                account=account,
                storage=self.storage,
                portfolio=self.portfolio,
                reporting_service=self.portfolio.reporting_service,
            )

        from src.app import PortfolioReadService

        return PortfolioReadService(
            account=account,
            storage=self.storage,
            portfolio=self.portfolio,
            reporting_service=self.portfolio.reporting_service,
        )

    def _account_runner(self, account: str) -> Any:
        if self.account_runner_factory is not None:
            return self.account_runner_factory(account)

        from src.app import DailyAccountNavService

        return DailyAccountNavService(
            account=account,
            storage=self.storage,
            portfolio=self.portfolio,
            read_service=self._read_service(account),
            holdings_preflight=self._holdings_preflight(),
            valuation_evidence_store=self._valuation_evidence_store_instance,
            calendar=self.calendar,
            option_close_now_utc=self.option_close_now_utc,
            option_close_fetcher=self.option_close_fetcher,
        )

    def _resolve_accounts(
        self,
        accounts: Any = None,
        account: Optional[str] = None,
        *,
        include_disabled_accounts: bool = False,
    ) -> Dict[str, Any]:
        allowed = resolve_nav_accounts(accounts, account=account)
        raw_accounts = accounts if accounts is not None else account
        target_accounts = normalize_accounts(raw_accounts)
        if target_accounts is not None:
            return {"success": True, "accounts": target_accounts, "source": "input"}

        discovery = AccountService(
            storage=self.storage,
            default_account=self.default_account,
        ).list_nav_accounts(
            include_default=False,
            strict_raw=True,
            include_disabled=include_disabled_accounts,
        )
        if not discovery.get("success"):
            return discovery
        return {
            "success": True,
            "accounts": [a for a in (discovery.get("accounts") or []) if a in allowed],
            "source": "holdings",
            "discovery": discovery,
            **(
                {"excluded_accounts": discovery["excluded_accounts"]}
                if discovery.get("excluded_accounts")
                else {}
            ),
        }

    def _disabled_account_item(
        self,
        account: str,
        nav_date: date,
    ) -> Optional[Dict[str, Any]]:
        if getattr(self.storage, "backend_name", None) != "sqlite":
            return None
        accounts_repo = getattr(self.storage, "accounts", None)
        if accounts_repo is None or not callable(getattr(accounts_repo, "get_account", None)):
            return None
        meta = accounts_repo.get_account(account)
        if meta is None:
            return None
        status = str(meta.get("status") or "active")
        nav_enabled = bool(meta.get("nav_enabled", True))
        if status == "archived" or not nav_enabled:
            return {
                "status": "skipped_account_disabled",
                "success": True,
                "account": account,
                "date": nav_date.isoformat(),
                "account_status": status,
                "nav_enabled": nav_enabled,
                "reason": "archived" if status == "archived" else "nav_disabled",
            }
        return None

    def _audit_duplicates(self, account: str) -> Optional[Dict[str, Any]]:
        audit = getattr(self.storage, "audit_nav_history_duplicates", None)
        if not callable(audit):
            return None
        result = audit(account=account)
        if result.get("duplicate_group_count", 0):
            return result
        return None

    def _existing_nav_item(self, account: str, nav_date: date) -> Optional[Dict[str, Any]]:
        get_nav_on_date = getattr(self.storage, "get_nav_on_date", None)
        if not callable(get_nav_on_date):
            return None
        existing = get_nav_on_date(account, nav_date)
        if not existing:
            return None
        record_id = getattr(existing, "record_id", None)
        details = dict(getattr(existing, "details", None) or {})
        task = None
        compensation = getattr(self.portfolio, "compensation", None)
        finder = getattr(compensation, "find_unresolved_by_related_record", None)
        if callable(finder) and record_id:
            task = finder(record_id)
        failed_snapshot = details.get("snapshot_persisted") is False or details.get("snapshot_status") == "failed"
        if failed_snapshot or task:
            task_id = details.get("snapshot_task_id") or (task or {}).get("task_id")
            retry_command = details.get("snapshot_retry_command")
            snapshot_error = details.get("snapshot_error") or (task or {}).get("error") or "holdings_snapshot recovery required"
            if not retry_command and task_id:
                retry_command = f"pm compensation retry --task-id {task_id} --confirm"
            return {
                "status": "recovery_required",
                "success": False,
                "account": account,
                "date": nav_date.isoformat(),
                "record_id": record_id,
                "nav": getattr(existing, "nav", None),
                "total_value": getattr(existing, "total_value", None),
                "snapshot_persisted": False,
                "snapshot_error": snapshot_error,
                "error": snapshot_error,
                "task_id": task_id,
                "retry_command": retry_command,
            }
        finality = evaluate_nav_finality(details, target_date=nav_date)
        if finality.eligible:
            return {
                "status": "skipped_existing_nav",
                "success": True,
                "account": account,
                "date": nav_date.isoformat(),
                "record_id": record_id,
                "nav": getattr(existing, "nav", None),
                "total_value": getattr(existing, "total_value", None),
                "finality": finality.finality,
            }
        return {
            "status": "existing_nav_not_final",
            "success": False,
            "account": account,
            "date": nav_date.isoformat(),
            "record_id": record_id,
            "nav": getattr(existing, "nav", None),
            "total_value": getattr(existing, "total_value", None),
            "finality": finality.finality,
            "finality_reason": finality.reason,
            "error": (
                "existing nav_history row is not finalized for the target date; "
                "classify or repair it before rerunning daily NAV"
            ),
        }

    @staticmethod
    def _summarize(items: list[Dict[str, Any]]) -> Dict[str, int]:
        summary: Dict[str, int] = {}
        for item in items:
            status = str(item.get("status") or ("ok" if item.get("success") else "failed"))
            summary[status] = summary.get(status, 0) + 1
        return summary

    def _run_account(
        self,
        *,
        target_account: str,
        resolved_nav_date: date,
        dry_run: bool,
        confirm: bool,
        overwrite_existing: bool,
        price_timeout: int,
        use_bulk_persist: bool,
        sync_futu_cash_mmf: bool,
        resolved_sync_futu_dry_run: bool,
        resolved_run_id: str,
        run_quote_pool: RunQuotePool,
        valuation_ref: Optional[str],
    ) -> Dict[str, Any]:
        stage = "account_nav"
        try:
            item_run_id = f"{resolved_run_id}:{target_account}"
            write_context = NavWriteContext(
                status="final",
                writer="daily-nav-job",
                write_reason=(
                    "canonical_daily_nav_replay"
                    if valuation_ref
                    else "canonical_daily_nav_job"
                ),
                nav_date=resolved_nav_date,
                run_id=item_run_id,
            )
            result = self._account_runner(target_account).run(
                nav_date=resolved_nav_date,
                price_timeout=price_timeout,
                dry_run=dry_run,
                confirm=confirm,
                overwrite_existing=overwrite_existing,
                use_bulk_persist=use_bulk_persist,
                sync_futu_cash_mmf=sync_futu_cash_mmf,
                sync_futu_dry_run=resolved_sync_futu_dry_run,
                run_id=item_run_id,
                nav_write_context=write_context,
                run_quote_pool=run_quote_pool,
                valuation_ref=valuation_ref,
            )
            result.setdefault("account", target_account)
            result.setdefault("date", resolved_nav_date.isoformat())
            result.setdefault(
                "status",
                "dry_run"
                if dry_run and result.get("success")
                else ("written" if result.get("success") else "failed"),
            )
            return result
        except Exception as exc:
            error = str(exc) or exc.__class__.__name__
            return {
                "status": "failed",
                "success": False,
                "account": target_account,
                "date": resolved_nav_date.isoformat(),
                "stage": stage,
                "error": error,
                "failure": {
                    "stage": stage,
                    "exception_type": exc.__class__.__name__,
                    "message": error,
                },
            }

    def _precheck_account(
        self,
        *,
        target_account: str,
        resolved_nav_date: date,
        overwrite_existing: bool,
    ) -> Optional[Dict[str, Any]]:
        stage = "duplicate_audit"
        try:
            duplicate_audit = self._audit_duplicates(target_account)
            if duplicate_audit:
                return {
                    "status": "nav_history_duplicate",
                    "success": False,
                    "account": target_account,
                    "date": resolved_nav_date.isoformat(),
                    "error": "nav_history has duplicate account/date records; repair before NAV write",
                    "duplicate_audit": duplicate_audit,
                }
            stage = "existing_nav_check"
            if not overwrite_existing:
                return self._existing_nav_item(
                    target_account,
                    resolved_nav_date,
                )
            return None
        except Exception as exc:
            error = str(exc) or exc.__class__.__name__
            return {
                "status": "failed",
                "success": False,
                "account": target_account,
                "date": resolved_nav_date.isoformat(),
                "stage": stage,
                "error": error,
                "failure": {
                    "stage": stage,
                    "exception_type": exc.__class__.__name__,
                    "message": error,
                },
            }

    def run(
        self,
        *,
        nav_date: Optional[Any] = None,
        run_date: Optional[Any] = None,
        accounts: Any = None,
        account: Optional[str] = None,
        price_timeout: int = 30,
        dry_run: bool = True,
        confirm: bool = False,
        overwrite_existing: bool = False,
        use_bulk_persist: bool = False,
        sync_futu_cash_mmf: bool = False,
        sync_futu_dry_run: Optional[bool] = None,
        force_non_business_day: bool = False,
        include_disabled_accounts: bool = False,
        run_id: Optional[str] = None,
        valuation_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        from src.run_id import new_run_id

        resolve_nav_accounts(accounts, account=account)
        resolved_nav_date = (
            _coerce_date(nav_date)
            if nav_date is not None and str(nav_date) != "auto"
            else self.calendar.default_nav_date(run_date=run_date)
        )
        resolved_run_id = run_id or new_run_id("daily-nav-job", account or "multi")
        calendar_info = self.calendar.explain(resolved_nav_date)

        if valuation_ref is not None:
            replay_accounts = normalize_accounts(account)
            if (
                not str(valuation_ref).strip()
                or not replay_accounts
                or len(replay_accounts) != 1
                or accounts is not None
                or nav_date is None
                or str(nav_date) == "auto"
                or sync_futu_cash_mmf
                or sync_futu_dry_run is not None
            ):
                return {
                    "success": False,
                    "status": "failed",
                    "stage": "valuation_evidence_preflight",
                    "error": (
                        "valuation replay requires one explicit account and nav_date, "
                        "and does not accept accounts or Futu sync flags"
                    ),
                    "date": resolved_nav_date.isoformat(),
                    "run_id": resolved_run_id,
                    "dry_run": dry_run,
                    "confirm": confirm,
                }
            try:
                self._valuation_evidence_store().load(
                    valuation_ref,
                    expected_account=replay_accounts[0],
                    expected_nav_date=resolved_nav_date,
                )
            except Exception as exc:
                error = str(exc) or exc.__class__.__name__
                return {
                    "success": False,
                    "status": "failed",
                    "stage": "valuation_evidence_preflight",
                    "error": error,
                    "failure": {
                        "stage": "valuation_evidence_preflight",
                        "exception_type": exc.__class__.__name__,
                        "message": error,
                    },
                    "date": resolved_nav_date.isoformat(),
                    "run_id": resolved_run_id,
                    "dry_run": dry_run,
                    "confirm": confirm,
                }

        if (not dry_run) and (not confirm):
            return {
                "success": False,
                "status": "failed",
                "error": "daily-nav-job write requires confirm=True",
                "date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
            }

        if (not calendar_info.get("business_day")) and not force_non_business_day:
            return {
                "success": True,
                "status": "skipped_non_business_day",
                "date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "calendar": calendar_info,
                "items": [],
                "summary": {"skipped_non_business_day": 1},
            }

        account_result = self._resolve_accounts(
            accounts=accounts,
            account=account,
            include_disabled_accounts=include_disabled_accounts,
        )
        if not account_result.get("success"):
            return {
                "success": False,
                "status": account_result.get("status") or "failed",
                "date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "error": account_result.get("error") or "failed to resolve accounts",
                "account_result": account_result,
            }

        excluded_accounts = list(account_result.get("excluded_accounts") or ())
        target_accounts = account_result.get("accounts") or []
        if not target_accounts:
            payload = {
                "success": True,
                "status": "skipped_no_accounts",
                "date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
                "calendar": calendar_info,
                "account_source": account_result.get("source"),
                "configured_accounts": nav_accounts(),
                "complete_account_scope": set(target_accounts) == set(nav_accounts()),
                "accounts": [],
                "items": [],
                "summary": {"skipped_no_accounts": 1},
            }
            if excluded_accounts:
                payload["excluded_accounts"] = excluded_accounts
            return payload

        items_by_account: Dict[str, Dict[str, Any]] = {}
        ready_accounts: list[str] = []
        for target_account in target_accounts:
            if not include_disabled_accounts:
                disabled_item = self._disabled_account_item(
                    target_account,
                    resolved_nav_date,
                )
                if disabled_item is not None:
                    items_by_account[target_account] = disabled_item
                    continue
            precheck = self._precheck_account(
                target_account=target_account,
                resolved_nav_date=resolved_nav_date,
                overwrite_existing=overwrite_existing,
            )
            if precheck is None:
                ready_accounts.append(target_account)
            else:
                items_by_account[target_account] = precheck

        run_quote_pool = RunQuotePool()
        resolved_sync_futu_dry_run = (
            True
            if dry_run
            else (False if sync_futu_dry_run is None else sync_futu_dry_run)
        )
        global_preflight = None
        if ready_accounts:
            global_trigger = {
                "mode": "daily_nav_global_preflight",
                "nav_date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "accounts": list(ready_accounts),
            }
            try:
                global_preflight = self._holdings_preflight().scan_global_orphans(
                    dry_run=dry_run,
                    confirm=confirm,
                    trigger=global_trigger,
                )
            except Exception as exc:
                global_preflight = {
                    "success": False,
                    "status": "holdings_preflight_failed",
                    "scope": "global",
                    "global_blocker": True,
                    "error": str(exc) or exc.__class__.__name__,
                }
            if not global_preflight.get("success"):
                for target_account in ready_accounts:
                    items_by_account[target_account] = {
                        **global_preflight,
                        "account": target_account,
                        "date": resolved_nav_date.isoformat(),
                    }
            else:
                for target_account in ready_accounts:
                    items_by_account[target_account] = self._run_account(
                        target_account=target_account,
                        resolved_nav_date=resolved_nav_date,
                        dry_run=dry_run,
                        confirm=confirm,
                        overwrite_existing=overwrite_existing,
                        price_timeout=price_timeout,
                        use_bulk_persist=use_bulk_persist,
                        sync_futu_cash_mmf=sync_futu_cash_mmf,
                        resolved_sync_futu_dry_run=resolved_sync_futu_dry_run,
                        resolved_run_id=resolved_run_id,
                        run_quote_pool=run_quote_pool,
                        valuation_ref=valuation_ref,
                    )

        items = [items_by_account[target_account] for target_account in target_accounts]

        summary = self._summarize(items)
        blocking_statuses = {
            "failed",
            "nav_history_duplicate",
            "recovery_required",
            "existing_nav_not_final",
            "holdings_confirmation_required",
            "holdings_evidence_unavailable",
            "holdings_preflight_failed",
        }
        has_blocker = any(str(item.get("status")) in blocking_statuses or item.get("success") is False for item in items)
        if not has_blocker:
            status = "completed"
        elif len(items) == 1 and items[0].get("status") in {"partial", "recovery_required"}:
            status = str(items[0]["status"])
        else:
            status = "failed" if len(items) == 1 else "partial"

        payload = {
            "success": not has_blocker,
            "status": status,
            "date": resolved_nav_date.isoformat(),
            "run_id": resolved_run_id,
            "dry_run": dry_run,
            "confirm": confirm,
            "calendar": calendar_info,
            "account_source": account_result.get("source"),
            "configured_accounts": nav_accounts(),
            "complete_account_scope": set(target_accounts) == set(nav_accounts()),
            "accounts": target_accounts,
            "items": items,
            "summary": summary,
            "pricing_summary": run_quote_pool.summary(),
            "global_holdings_preflight": global_preflight,
        }
        if excluded_accounts:
            payload["excluded_accounts"] = excluded_accounts
        return payload
