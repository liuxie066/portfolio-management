"""Account registry & lightweight AccountGroup management + 80-digit read-only aggregation.

Implements v7 §4.1, §4.2, & §5.3(四):
- Evidence-based ``sync_mode`` derivation (never hardcodes account names).
- Safe CRUD for ``accounts`` and ``account_groups`` (relation mapping only;
  never copies holding rows or fabricates composite NAV/returns).
- Archiving an account or deleting a group requires explicit ``confirm=True``.
- Read-only group & ad-hoc overview powered by ``src/domain/group_aggregation.py``
  in an 80-digit Decimal context, keeping unpriced/missing-FX/failed members
  honestly represented as ``null`` with ``composite_nav_supported=False``.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
import inspect
import re
import sqlite3
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from src import config
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.domain.group_aggregation import (
    ValuationRow,
    aggregate_account_distribution,
    aggregate_group_holdings,
)
from src.domain.holding_values import holding_broker_scope
from src.models import AssetType, FUTU_PENDING_ASSET_ID
from src.storage.sqlite.connection import (
    NumericDomainError,
    parse_strict_decimal,
    validate_contract_multiplier,
)


_ACCOUNT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_UNSET = object()


class AccountGroupError(ValueError):
    """Structured error for account and account-group management."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.status_code = int(status_code)
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "status_code": self.status_code,
            "error": str(self),
            **({"details": dict(self.details)} if self.details else {}),
        }


def validate_account_slug(account_id: Any) -> str:
    """Validate canonical lowercase account slug ``^[a-z0-9][a-z0-9_-]{0,63}$``."""
    if not isinstance(account_id, str) or account_id != account_id.strip():
        raise AccountGroupError(
            f"account_id must be a trimmed lowercase slug: {account_id!r}",
            code="INVALID_ACCOUNT_ID",
            status_code=422,
            details={"account_id": account_id},
        )
    if not _ACCOUNT_SLUG_RE.match(account_id):
        raise AccountGroupError(
            f"account_id does not match canonical slug ^[a-z0-9][a-z0-9_-]{{0,63}}$: {account_id!r}",
            code="INVALID_ACCOUNT_ID",
            status_code=422,
            details={"account_id": account_id},
        )
    return account_id


def derive_account_sync_mode(
    account_id: str,
    *,
    holding_brokers: Iterable[str] = (),
    futu_profiles: Optional[Mapping[str, Any]] = None,
    evidence_store: Optional[FutuSyncEvidenceStore] = None,
) -> str:
    """Derive ``hybrid`` / ``futu_opend`` / ``manual`` purely from runtime evidence."""
    profiles = (
        dict(futu_profiles)
        if futu_profiles is not None
        else dict(config.get("futu.profiles", {}) or {})
    )
    store = evidence_store or FutuSyncEvidenceStore()
    manages_cash = bool(store.manages_cash(account_id))
    has_futu_profile = account_id in profiles

    has_futu_holding = False
    has_non_futu_holding = False
    for raw_broker in holding_brokers:
        scope = holding_broker_scope(str(raw_broker or ""))
        if scope == "futu":
            has_futu_holding = True
        elif scope == "non_futu":
            has_non_futu_holding = True

    has_futu = has_futu_profile or manages_cash or has_futu_holding
    if has_futu and has_non_futu_holding:
        return "hybrid"
    if has_futu:
        return "futu_opend"
    return "manual"


def _dedup_ordered_ids(account_ids: Iterable[Any]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in account_ids:
        cleaned = str(raw or "").strip()
        if not cleaned:
            raise AccountGroupError(
                "account_ids cannot contain blank entries",
                code="INVALID_ACCOUNT_ID",
                status_code=422,
            )
        if cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


class _ReadOnlyStorageView:
    """Non-mutating storage proxy that permits cache reads and forbids cache writes."""

    def __init__(self, wrapped: Any) -> None:
        self._wrapped = wrapped

    def save_price(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


class _ReadOnlyPriceFetcherView:
    """Non-mutating read-only adapter around a writable PriceFetcher instance."""

    def __init__(self, wrapped: Any) -> None:
        from src.pricing.fx import FxRateService
        from src.pricing.service import PriceService

        self._wrapped = wrapped
        self.storage = (
            _ReadOnlyStorageView(wrapped.storage)
            if getattr(wrapped, "storage", None) is not None
            else None
        )
        self.use_cache = bool(getattr(wrapped, "use_cache", False)) and self.storage is not None
        self.cache_writes = False
        raw_fx = getattr(wrapped, "fx_service", None)
        if isinstance(raw_fx, FxRateService) and bool(getattr(raw_fx, "cache_writes", True)):
            ro_fx = FxRateService(
                raw_fx.session,
                cache_file=raw_fx.cache_file,
                cache_writes=False,
            )
            ro_fx._rate_cache = dict(getattr(raw_fx, "_rate_cache", {}) or {})
            ro_fx._rate_cache_time = getattr(raw_fx, "_rate_cache_time", None)
            ro_fx._rate_cache_sources = dict(getattr(raw_fx, "_rate_cache_sources", {}) or {})
            for attr_name, attr_val in getattr(raw_fx, "__dict__", {}).items():
                if attr_name in {
                    "fetch_exchange_rates",
                    "fetch_exchange_rates_with_evidence",
                } or attr_name.startswith("_fetch_from_"):
                    setattr(ro_fx, attr_name, attr_val)
            self.fx_service = ro_fx
        else:
            self.fx_service = raw_fx
        self.price_service = PriceService.for_price_fetcher(self)

    def _fetch_exchange_rates(
        self,
        max_retries: int = 3,
        *,
        deadline: float | None = None,
    ):
        if self.fx_service is not None:
            return self.fx_service.fetch_exchange_rates(
                max_retries=max_retries,
                deadline=deadline,
            )
        return self._wrapped._fetch_exchange_rates(max_retries=max_retries, deadline=deadline)

    def _fetch_realtime(
        self,
        code: str,
        asset_name: str,
        asset_type: Any = None,
        *,
        deadline: float | None = None,
    ):
        from src.price_fetcher import PriceFetcher

        if (
            "_fetch_realtime" in getattr(self._wrapped, "__dict__", {})
            or type(self._wrapped)._fetch_realtime is not PriceFetcher._fetch_realtime
        ):
            fn = self._wrapped._fetch_realtime
            args: list[Any] = [code, asset_name]
            if asset_type is not None:
                try:
                    sig = inspect.signature(fn)
                    pos_params = [
                        p
                        for p in sig.parameters.values()
                        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    ]
                    has_varargs = any(
                        p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
                    )
                    if has_varargs or len(pos_params) >= 3:
                        args.append(asset_type)
                except (TypeError, ValueError):
                    args.append(asset_type)
            return AccountGroupService._call_with_supported_kwargs(fn, *args, deadline=deadline)
        return PriceFetcher._fetch_realtime(
            self,
            code,
            asset_name,
            asset_type,
            deadline=deadline,
        )

    def fetch(self, code: str, asset_name: Optional[str] = None, **kwargs: Any):
        from src.price_fetcher import PriceFetcher

        if (
            "fetch" in getattr(self._wrapped, "__dict__", {})
            or type(self._wrapped).fetch is not PriceFetcher.fetch
        ):
            return AccountGroupService._call_with_supported_kwargs(
                self._wrapped.fetch,
                code,
                asset_name=asset_name,
                **kwargs,
            )
        return self.price_service.fetch(
            code,
            asset_name or "",
            **kwargs,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


class AccountGroupService:
    """Application service for accounts, account groups, and lossless group aggregation."""

    def __init__(
        self,
        *,
        storage: Any,
        evidence_store: Optional[FutuSyncEvidenceStore] = None,
        price_evaluator: Optional[Callable[[str, list[dict[str, Any]], int], dict[str, Any]]] = None,
        price_fetcher: Optional[Any] = None,
        futu_profiles: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.storage = storage
        self.evidence_store = evidence_store or FutuSyncEvidenceStore()
        self.price_evaluator = price_evaluator
        self.price_fetcher = price_fetcher
        self._explicit_futu_profiles = (
            dict(futu_profiles) if futu_profiles is not None else None
        )

    def _require_sqlite_storage(self) -> None:
        if (
            getattr(self.storage, "backend_name", None) != "sqlite"
            or not hasattr(self.storage, "accounts")
            or not hasattr(self.storage, "groups")
        ):
            raise AccountGroupError(
                "account and account-group management requires the SQLite primary storage backend",
                code="UNSUPPORTED_STORAGE_BACKEND",
                status_code=501,
                details={"backend": getattr(self.storage, "backend_name", None)},
            )

    def _futu_profiles(self) -> dict[str, Any]:
        if self._explicit_futu_profiles is not None:
            return dict(self._explicit_futu_profiles)
        return dict(config.get("futu.profiles", {}) or {})

    def _account_holding_rows(self, account_id: str) -> list[dict[str, Any]]:
        holdings_repo = getattr(self.storage, "holdings", None)
        if holdings_repo is not None and hasattr(holdings_repo, "list_holding_decimal_rows"):
            return list(holdings_repo.list_holding_decimal_rows(account=account_id))
        result: list[dict[str, Any]] = []
        for holding in self.storage.get_holdings(account=account_id, include_empty=False):
            result.append({
                "record_id": holding.record_id,
                "account": holding.account,
                "broker": holding.broker,
                "asset_id": holding.asset_id,
                "asset_name": holding.asset_name,
                "asset_type": holding.asset_type.value if hasattr(holding.asset_type, "value") else str(holding.asset_type),
                "quantity": str(holding.quantity),
                "avg_cost": str(holding.avg_cost) if holding.avg_cost is not None else None,
                "contract_multiplier": holding.contract_multiplier,
                "currency": holding.currency,
                "asset_class": holding.asset_class.value if hasattr(holding.asset_class, "value") else holding.asset_class,
                "industry": holding.industry.value if hasattr(holding.industry, "value") else holding.industry,
                "data_source": "manual",
            })
        return result

    def _enrich_account(self, account_row: dict[str, Any]) -> dict[str, Any]:
        account_id = account_row["account_id"]
        holding_rows = self._account_holding_rows(account_id)
        nonzero_rows = [
            row for row in holding_rows
            if parse_strict_decimal(row["quantity"], field_name="quantity") != 0
        ]
        brokers = sorted({str(row["broker"]) for row in nonzero_rows if row.get("broker")})
        derived_mode = derive_account_sync_mode(
            account_id,
            holding_brokers=brokers,
            futu_profiles=self._futu_profiles(),
            evidence_store=self.evidence_store,
        )
        latest_nav = self.storage.get_latest_nav(account_id)
        latest_nav_date = latest_nav.date.isoformat() if latest_nav is not None else None
        return {
            **account_row,
            "derived_sync_mode": derived_mode,
            "brokers": brokers,
            "holding_count": len(nonzero_rows),
            "latest_nav_date": latest_nav_date,
        }

    # ========== Account CRUD ==========

    def list_accounts(self, *, include_archived: bool = True) -> dict[str, Any]:
        self._require_sqlite_storage()
        rows = self.storage.accounts.list_accounts(include_archived=include_archived)
        enriched = [self._enrich_account(row) for row in rows]
        return {
            "success": True,
            "accounts": enriched,
            "count": len(enriched),
        }

    def get_account(self, account_id: str) -> dict[str, Any]:
        self._require_sqlite_storage()
        cleaned = str(account_id or "").strip()
        if not cleaned:
            raise AccountGroupError(
                "account_id is required",
                code="INVALID_ACCOUNT_ID",
                status_code=422,
            )
        row = self.storage.accounts.get_account(cleaned)
        if row is None:
            raise AccountGroupError(
                f"account not found: {cleaned}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
                details={"account_id": cleaned},
            )
        return {
            "success": True,
            "account": self._enrich_account(row),
        }

    def create_account(
        self,
        *,
        account_id: str,
        display_name: Optional[str] = None,
        account_kind: str = "standard",
        base_currency: str = "CNY",
        sync_mode: Optional[str] = None,
        nav_enabled: bool = True,
        start_year: Optional[int] = None,
        notes: Optional[str] = None,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        self._require_sqlite_storage()
        slug = validate_account_slug(account_id)
        if self.storage.accounts.get_account(slug) is not None:
            raise AccountGroupError(
                f"account already exists: {slug}",
                code="ACCOUNT_ALREADY_EXISTS",
                status_code=409,
                details={"account_id": slug},
            )
        resolved_sync_mode = (
            sync_mode
            if sync_mode is not None
            else derive_account_sync_mode(
                slug,
                futu_profiles=self._futu_profiles(),
                evidence_store=self.evidence_store,
            )
        )
        try:
            created = self.storage.accounts.create_account(
                account_id=slug,
                display_name=display_name or slug,
                account_kind=account_kind,
                base_currency=base_currency,
                sync_mode=resolved_sync_mode,
                nav_enabled=bool(nav_enabled),
                start_year=start_year,
                status="active",
                notes=notes,
                actor=actor,
                reason=reason,
            )
        except sqlite3.IntegrityError as exc:
            raise AccountGroupError(
                f"account already exists: {slug}",
                code="ACCOUNT_ALREADY_EXISTS",
                status_code=409,
                details={"account_id": slug},
            ) from exc
        except ValueError as exc:
            raise AccountGroupError(
                str(exc),
                code="INVALID_ACCOUNT_PAYLOAD",
                status_code=422,
            ) from exc
        return {
            "success": True,
            "account": self._enrich_account(created),
        }

    def update_account(
        self,
        account_id: str,
        *,
        display_name: Any = _UNSET,
        account_kind: Any = _UNSET,
        base_currency: Any = _UNSET,
        sync_mode: Any = _UNSET,
        nav_enabled: Any = _UNSET,
        start_year: Any = _UNSET,
        status: Any = _UNSET,
        notes: Any = _UNSET,
        confirm: bool = False,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        self._require_sqlite_storage()
        cleaned = str(account_id or "").strip()
        existing = self.storage.accounts.get_account(cleaned) if cleaned else None
        if existing is None:
            raise AccountGroupError(
                f"account not found: {account_id!r}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
                details={"account_id": account_id},
            )
        if status == "archived" and existing["status"] != "archived" and not confirm:
            raise AccountGroupError(
                "archiving an account requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
                details={"account_id": cleaned, "requested_status": "archived"},
            )
        kwargs: dict[str, Any] = {
            "actor": actor,
            "reason": reason,
        }
        for key, val in (
            ("display_name", display_name),
            ("account_kind", account_kind),
            ("base_currency", base_currency),
            ("sync_mode", sync_mode),
            ("nav_enabled", nav_enabled),
            ("start_year", start_year),
            ("status", status),
            ("notes", notes),
        ):
            if val is not _UNSET:
                kwargs[key] = val
        try:
            updated = self.storage.accounts.update_account(cleaned, **kwargs)
        except KeyError as exc:
            raise AccountGroupError(
                f"account not found: {cleaned}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
            ) from exc
        except ValueError as exc:
            raise AccountGroupError(
                str(exc),
                code="INVALID_ACCOUNT_PAYLOAD",
                status_code=422,
            ) from exc
        return {
            "success": True,
            "account": self._enrich_account(updated),
        }

    # ========== AccountGroup CRUD ==========

    def list_groups(self, *, include_archived: bool = False) -> dict[str, Any]:
        self._require_sqlite_storage()
        groups = self.storage.groups.list_groups(include_archived=include_archived)
        return {
            "success": True,
            "groups": groups,
            "count": len(groups),
            "composite_nav_supported": False,
        }

    def get_group(self, group_id: str) -> dict[str, Any]:
        self._require_sqlite_storage()
        group = self.storage.groups.get_group(group_id)
        if group is None:
            raise AccountGroupError(
                f"account group not found: {group_id}",
                code="GROUP_NOT_FOUND",
                status_code=404,
                details={"group_id": group_id},
            )
        return {
            "success": True,
            "group": group,
            "composite_nav_supported": False,
        }

    def _validate_group_member_accounts(
        self,
        account_ids: Iterable[Any],
        *,
        allow_archived: bool = False,
    ) -> list[str]:
        ordered = _dedup_ordered_ids(account_ids)
        missing: list[str] = []
        archived: list[str] = []
        for acc_id in ordered:
            row = self.storage.accounts.get_account(acc_id)
            if row is None:
                missing.append(acc_id)
            elif not allow_archived and row["status"] == "archived":
                archived.append(acc_id)
        if missing:
            raise AccountGroupError(
                f"group member account(s) not found: {missing}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
                details={"missing_account_ids": missing},
            )
        if archived:
            raise AccountGroupError(
                f"archived account(s) cannot be added to a group: {archived}",
                code="ARCHIVED_ACCOUNT_NOT_ALLOWED",
                status_code=409,
                details={"archived_account_ids": archived},
            )
        return ordered

    def create_group(
        self,
        *,
        name: str,
        account_ids: Iterable[str] = (),
        group_id: Optional[str] = None,
        description: Optional[str] = None,
        display_order: int = 0,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        self._require_sqlite_storage()
        members = self._validate_group_member_accounts(account_ids, allow_archived=False)
        try:
            created = self.storage.groups.create_group(
                name=name,
                group_id=group_id,
                description=description,
                display_order=display_order,
                account_ids=members,
                actor=actor,
                reason=reason,
            )
        except sqlite3.IntegrityError as exc:
            raise AccountGroupError(
                f"account group name or id already exists: {name!r}",
                code="GROUP_ALREADY_EXISTS",
                status_code=409,
                details={"name": name, "group_id": group_id},
            ) from exc
        except ValueError as exc:
            raise AccountGroupError(
                str(exc),
                code="INVALID_GROUP_PAYLOAD",
                status_code=422,
            ) from exc
        return {
            "success": True,
            "group": created,
            "composite_nav_supported": False,
        }

    def update_group(
        self,
        group_id: str,
        *,
        name: Any = _UNSET,
        description: Any = _UNSET,
        display_order: Any = _UNSET,
        archived: Any = _UNSET,
        account_ids: Any = _UNSET,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        self._require_sqlite_storage()
        existing = self.storage.groups.get_group(group_id)
        if existing is None:
            raise AccountGroupError(
                f"account group not found: {group_id}",
                code="GROUP_NOT_FOUND",
                status_code=404,
                details={"group_id": group_id},
            )
        kwargs: dict[str, Any] = {"actor": actor, "reason": reason}
        if name is not _UNSET:
            kwargs["name"] = name
        if description is not _UNSET:
            kwargs["description"] = description
        if display_order is not _UNSET:
            kwargs["display_order"] = display_order
        if archived is not _UNSET:
            kwargs["archived"] = archived
        if account_ids is not _UNSET:
            kwargs["account_ids"] = self._validate_group_member_accounts(
                account_ids,
                allow_archived=False,
            )
        try:
            updated = self.storage.groups.update_group(group_id, **kwargs)
        except sqlite3.IntegrityError as exc:
            raise AccountGroupError(
                f"account group name already exists: {name!r}",
                code="GROUP_ALREADY_EXISTS",
                status_code=409,
            ) from exc
        except KeyError as exc:
            raise AccountGroupError(
                f"account group not found: {group_id}",
                code="GROUP_NOT_FOUND",
                status_code=404,
            ) from exc
        except ValueError as exc:
            raise AccountGroupError(
                str(exc),
                code="INVALID_GROUP_PAYLOAD",
                status_code=422,
            ) from exc
        return {
            "success": True,
            "group": updated,
            "composite_nav_supported": False,
        }

    def delete_group(
        self,
        group_id: str,
        *,
        confirm: bool = False,
        actor: str = "system",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        """Delete ONLY the group mapping; never touches underlying accounts or holdings."""
        self._require_sqlite_storage()
        if not confirm:
            raise AccountGroupError(
                "deleting an account group requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
                details={"group_id": group_id},
            )
        deleted = self.storage.groups.delete_group(group_id, actor=actor, reason=reason)
        if not deleted:
            raise AccountGroupError(
                f"account group not found: {group_id}",
                code="GROUP_NOT_FOUND",
                status_code=404,
                details={"group_id": group_id},
            )
        return {
            "success": True,
            "deleted": True,
            "group_id": group_id,
        }

    # ========== Read-Only 80-Digit Group & Ad-Hoc Overview ==========

    @staticmethod
    def _extract_quote_fields(
        quote: Any,
    ) -> tuple[Optional[Decimal], Optional[Decimal], bool]:
        """Extract ``(unit_price, cny_price, is_stale)`` from dict or PriceCache object."""
        if quote is None:
            return None, None, False
        if isinstance(quote, Mapping):
            raw_price = quote.get("price")
            raw_cny_price = quote.get("cny_price")
            is_stale = bool(
                quote.get("is_stale")
                or quote.get("stale")
                or quote.get("cache_status") == "stale_fallback"
            )
        else:
            raw_price = getattr(quote, "price", None)
            raw_cny_price = getattr(quote, "cny_price", None)
            is_stale = bool(
                getattr(quote, "is_stale", False)
                or getattr(quote, "stale", False)
            )
        if raw_price is None:
            return None, None, is_stale
        unit_price = parse_strict_decimal(raw_price, field_name="unit_price")
        if unit_price <= 0:
            return None, None, is_stale
        cny_price: Optional[Decimal] = None
        if raw_cny_price is not None:
            parsed_cny = parse_strict_decimal(raw_cny_price, field_name="cny_price")
            if parsed_cny > 0:
                cny_price = parsed_cny
        return unit_price, cny_price, is_stale

    @staticmethod
    def _call_with_supported_kwargs(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return fn(*args, **kwargs)
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(*args, **kwargs)
        filtered = {k: v for k, v in kwargs.items() if k in params}
        return fn(*args, **filtered)

    def _resolve_readonly_price_fetcher(self) -> Any:
        pf = self.price_fetcher
        if pf is None:
            return None
        fx_service = getattr(pf, "fx_service", None)
        if bool(getattr(pf, "cache_writes", False)) or bool(getattr(fx_service, "cache_writes", False)):
            return _ReadOnlyPriceFetcherView(pf)
        return pf

    def _fetch_readonly_fx_rates(
        self,
        *,
        deadline: Optional[float],
        fetcher: Any = None,
    ) -> Optional[Mapping[str, Any]]:
        active_fetcher = fetcher if fetcher is not None else self._resolve_readonly_price_fetcher()
        if active_fetcher is None:
            return None
        fx_service = getattr(active_fetcher, "fx_service", None)
        if fx_service is not None:
            fetch_fn = getattr(fx_service, "fetch_exchange_rates", None)
            if callable(fetch_fn):
                res = self._call_with_supported_kwargs(fetch_fn, deadline=deadline)
                if isinstance(res, Mapping):
                    return res
        fallback_fn = getattr(active_fetcher, "_fetch_exchange_rates", None)
        if callable(fallback_fn):
            res = self._call_with_supported_kwargs(fallback_fn, deadline=deadline)
            if isinstance(res, Mapping):
                return res
        return None

    def _fetch_readonly_price(
        self,
        *,
        asset_id: str,
        asset_name: str,
        asset_type_map: Mapping[str, Any],
        deadline: Optional[float],
        fetcher: Any = None,
    ) -> Any:
        active_fetcher = fetcher if fetcher is not None else self._resolve_readonly_price_fetcher()
        if active_fetcher is None:
            return None
        fetch_fn = getattr(active_fetcher, "fetch", None)
        if not callable(fetch_fn):
            return None
        return self._call_with_supported_kwargs(
            fetch_fn,
            asset_id,
            asset_name=asset_name,
            asset_type_map=asset_type_map,
            deadline=deadline,
        )

    def _default_evaluate_account(
        self,
        account_id: str,
        holding_rows: list[dict[str, Any]],
        price_timeout: int,
    ) -> dict[str, Any]:
        """Convert SQLite decimal rows to ValuationRow using read-only PriceFetcher / local cache."""
        deadline = time.monotonic() + max(1, int(price_timeout))
        ro_fetcher = self._resolve_readonly_price_fetcher()
        fx_rates: dict[str, Decimal] = {"CNY": Decimal("1")}
        missing_fx: set[str] = set()
        currencies = {str(row["currency"]).upper() for row in holding_rows if str(row.get("currency") or "").strip()}
        foreign_currencies = currencies - {"CNY"}
        if foreign_currencies:
            try:
                raw_rates = self._fetch_readonly_fx_rates(deadline=deadline, fetcher=ro_fetcher)
                if raw_rates:
                    for ccy in foreign_currencies:
                        val = raw_rates.get(f"{ccy}CNY")
                        if val is None:
                            val = raw_rates.get(ccy)
                        if val is not None:
                            parsed_rate = parse_strict_decimal(val, field_name=f"{ccy}CNY")
                            if parsed_rate > 0:
                                fx_rates[ccy] = parsed_rate
            except Exception:
                pass
            for ccy in foreign_currencies:
                if ccy not in fx_rates:
                    cached_fx = self.storage.get_price(f"{ccy}CNY", allow_expired=True)
                    fx_price, _, _ = self._extract_quote_fields(cached_fx)
                    if fx_price is not None:
                        fx_rates[ccy] = fx_price
                    else:
                        missing_fx.add(ccy)

        asset_type_map: dict[str, AssetType] = {}
        for row in holding_rows:
            try:
                asset_type_map[str(row["asset_id"])] = AssetType(str(row["asset_type"]).lower())
            except ValueError:
                pass

        valuation_rows: list[ValuationRow] = []
        missing_price_codes: list[str] = []
        stale_price_codes: list[str] = []

        for row in holding_rows:
            qty = parse_strict_decimal(row["quantity"], field_name="quantity")
            if qty == 0:
                continue
            asset_id = str(row["asset_id"])
            asset_name = str(row["asset_name"])
            asset_type = str(row["asset_type"]).lower()
            currency = str(row["currency"]).upper()
            mult = row.get("contract_multiplier")
            parsed_option_mult: Optional[int] = None
            invalid_contract = False
            if asset_id.upper() == FUTU_PENDING_ASSET_ID and (
                asset_id != FUTU_PENDING_ASSET_ID
                or asset_type != AssetType.OTHER.value
                or currency != "CNY"
            ):
                invalid_contract = True
            if asset_type == AssetType.OPTION.value:
                try:
                    parsed_option_mult = (
                        validate_contract_multiplier(mult, field_name="contract_multiplier")
                        if mult not in (None, "")
                        else None
                    )
                except NumericDomainError:
                    parsed_option_mult = None
                if parsed_option_mult is None or qty != qty.to_integral_value():
                    invalid_contract = True
            is_cash_unit = (
                not invalid_contract
                and (
                    asset_type in {AssetType.CASH.value, AssetType.MMF.value}
                    or asset_id == FUTU_PENDING_ASSET_ID
                )
            )
            unit_price: Optional[Decimal] = None
            cny_price: Optional[Decimal] = None
            price_status: Optional[str] = "ok"
            fx_currency: Optional[str] = None

            if invalid_contract:
                price_status = "invalid_contract"
                missing_price_codes.append(asset_id)
            elif is_cash_unit:
                unit_price = Decimal("1")
                if currency in fx_rates:
                    cny_price = fx_rates[currency]
                else:
                    price_status = "missing_fx"
                    fx_currency = currency
            else:
                quote: Any = None
                if ro_fetcher is not None:
                    try:
                        quote = self._fetch_readonly_price(
                            asset_id=asset_id,
                            asset_name=asset_name,
                            asset_type_map=asset_type_map,
                            deadline=deadline,
                            fetcher=ro_fetcher,
                        )
                    except Exception:
                        quote = None
                if quote is None:
                    quote = self.storage.get_price(asset_id, allow_expired=True)
                parsed_unit, parsed_cny, is_stale = self._extract_quote_fields(quote)
                if parsed_unit is None:
                    price_status = "missing_price"
                    missing_price_codes.append(asset_id)
                else:
                    unit_price = parsed_unit
                    if parsed_cny is not None:
                        cny_price = parsed_cny
                    elif currency in fx_rates:
                        with localcontext() as ctx:
                            ctx.prec = 80
                            cny_price = unit_price * fx_rates[currency]
                    else:
                        price_status = "missing_fx"
                        fx_currency = currency
                        missing_fx.add(currency)
                    if is_stale and price_status == "ok":
                        price_status = "stale"
                        stale_price_codes.append(asset_id)

            valuation_rows.append(
                ValuationRow(
                    account=account_id,
                    broker=str(row["broker"]),
                    asset_id=asset_id,
                    asset_name=asset_name,
                    asset_type=asset_type,
                    currency=currency,
                    quantity=qty,
                    unit_price=unit_price,
                    cny_price=cny_price,
                    contract_multiplier=(
                        parsed_option_mult
                        if (not invalid_contract and asset_type == AssetType.OPTION.value)
                        else None
                    ),
                    market_value_cny=None,
                    asset_class=row.get("asset_class"),
                    industry=row.get("industry"),
                    price_status=price_status,
                    fx_currency=fx_currency,
                )
            )
        return {
            "rows": valuation_rows,
            "missing_price_codes": missing_price_codes,
            "missing_fx_currencies": sorted(missing_fx),
            "stale_price_codes": stale_price_codes,
        }

    def _evaluate_accounts(
        self,
        account_ids: Sequence[str],
        *,
        price_timeout: int = 30,
        include_cash: bool = True,
    ) -> dict[str, Any]:
        all_rows: list[ValuationRow | Mapping[str, Any]] = []
        failed_accounts: list[dict[str, Any]] = []
        extra_missing_prices: list[str] = []
        extra_missing_fx: list[str] = []
        extra_stale_prices: list[str] = []
        account_meta: dict[str, dict[str, Any]] = {}

        for acc_id in account_ids:
            acc_row = self.storage.accounts.get_account(acc_id)
            latest_nav = self.storage.get_latest_nav(acc_id)
            account_meta[acc_id] = {
                "display_name": acc_row["display_name"] if acc_row else acc_id,
                "status": acc_row["status"] if acc_row else "active",
                "sync_mode": acc_row["sync_mode"] if acc_row else "manual",
                "online_sync_at_utc": acc_row["online_sync_at_utc"] if acc_row else None,
                "manual_snapshot_at_utc": acc_row["manual_snapshot_at_utc"] if acc_row else None,
                "latest_nav_date": latest_nav.date.isoformat() if latest_nav is not None else None,
            }
            try:
                holding_rows = self._account_holding_rows(acc_id)
                if not include_cash:
                    holding_rows = [
                        row for row in holding_rows
                        if str(row.get("asset_type") or "").lower() not in {AssetType.CASH.value, AssetType.MMF.value}
                    ]
                if self.price_evaluator is not None:
                    evaluated = self.price_evaluator(acc_id, holding_rows, price_timeout)
                else:
                    evaluated = self._default_evaluate_account(acc_id, holding_rows, price_timeout)
                all_rows.extend(evaluated.get("rows") or ())
                extra_missing_prices.extend(evaluated.get("missing_price_codes") or ())
                extra_missing_fx.extend(evaluated.get("missing_fx_currencies") or ())
                extra_stale_prices.extend(evaluated.get("stale_price_codes") or ())
            except Exception as exc:
                failed_accounts.append({
                    "account": acc_id,
                    "error": str(exc) or exc.__class__.__name__,
                })

        aggregated = aggregate_group_holdings(
            all_rows,
            account_ids=account_ids,
            failed_accounts=failed_accounts,
            extra_missing_price_codes=extra_missing_prices,
            extra_missing_fx_currencies=extra_missing_fx,
            extra_stale_price_codes=extra_stale_prices,
        )
        for item in aggregated["by_account"]:
            meta = account_meta.get(item["account_id"], {})
            item.update(meta)
        return aggregated

    def get_group_overview(
        self,
        group_id: str,
        *,
        price_timeout: int = 30,
        include_cash: bool = True,
    ) -> dict[str, Any]:
        """Read-only lossless 80-digit aggregation for a persisted AccountGroup."""
        self._require_sqlite_storage()
        group = self.storage.groups.get_group(group_id)
        if group is None:
            raise AccountGroupError(
                f"account group not found: {group_id}",
                code="GROUP_NOT_FOUND",
                status_code=404,
                details={"group_id": group_id},
            )
        aggregated = self._evaluate_accounts(
            group["account_ids"],
            price_timeout=price_timeout,
            include_cash=include_cash,
        )
        return {
            "success": True,
            "group": group,
            "account_ids": list(group["account_ids"]),
            **aggregated,
        }

    def get_adhoc_group_overview(
        self,
        account_ids: Iterable[str],
        *,
        price_timeout: int = 30,
        include_cash: bool = True,
    ) -> dict[str, Any]:
        """Read-only lossless 80-digit aggregation for an ad-hoc selection of accounts."""
        self._require_sqlite_storage()
        ordered = self._validate_group_member_accounts(account_ids, allow_archived=True)
        if not ordered:
            raise AccountGroupError(
                "adhoc group overview requires at least one account_id",
                code="INVALID_ACCOUNT_ID",
                status_code=422,
            )
        aggregated = self._evaluate_accounts(
            ordered,
            price_timeout=price_timeout,
            include_cash=include_cash,
        )
        return {
            "success": True,
            "adhoc": True,
            "account_ids": ordered,
            **aggregated,
        }

    def get_account_distribution(
        self,
        account_id: str,
        *,
        price_timeout: int = 30,
        include_cash: bool = True,
    ) -> dict[str, Any]:
        """Read-only 80-digit lossless distribution for one account."""
        self._require_sqlite_storage()
        cleaned = str(account_id or "").strip()
        if not cleaned or self.storage.accounts.get_account(cleaned) is None:
            raise AccountGroupError(
                f"account not found: {account_id!r}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
            )
        holding_rows = self._account_holding_rows(cleaned)
        if not include_cash:
            holding_rows = [
                row for row in holding_rows
                if str(row.get("asset_type") or "").lower() not in {AssetType.CASH.value, AssetType.MMF.value}
            ]
        if self.price_evaluator is not None:
            evaluated = self.price_evaluator(cleaned, holding_rows, price_timeout)
        else:
            evaluated = self._default_evaluate_account(cleaned, holding_rows, price_timeout)
        dist = aggregate_account_distribution(
            evaluated.get("rows") or (),
            account_id=cleaned,
            extra_missing_price_codes=evaluated.get("missing_price_codes") or (),
            extra_missing_fx_currencies=evaluated.get("missing_fx_currencies") or (),
            extra_stale_price_codes=evaluated.get("stale_price_codes") or (),
        )
        return {
            "success": True,
            **dist,
        }


__all__ = [
    "AccountGroupError",
    "AccountGroupService",
    "derive_account_sync_mode",
    "validate_account_slug",
]
