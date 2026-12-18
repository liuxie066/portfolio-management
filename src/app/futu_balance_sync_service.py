"""Observe Futu CASH and synchronize MMF plus stock/ETF holdings."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from src.domain.holding_values import canonical_holding_number
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import uuid
from typing import Any, Dict, Optional, Protocol, Sequence

from src import config
from src.domain.holding_mutations import HoldingMutationConflictError, holding_state_digest
from src.domain.holdings import (
    ProviderNumericFact,
    ProviderValueState,
    asset_class_for_economic_exposure,
)
from src.models import (
    CASH_ASSET_ID,
    FUTU_PENDING_ASSET_ID,
    AssetClass,
    AssetType,
    Currency,
    MMF_ASSET_ID,
    Holding,
)
from src.process_lock import account_lock_key, process_lock
from src.pricing.payload import positive_finite_decimal

from .cash_service import CashService
from .futu_sync_evidence import (
    FUTU_HOLDINGS_DIGEST_VERSION,
    FutuSyncEvidenceStore,
    futu_holdings_digest,
)
from .futu_sync_reconciler import FutuSyncReconciler
from .futu_cost_basis import AdoptedPosition, CostDecisionSnapshot, FutuPositionProofError, FutuPositionTarget, adopt_position, can_adopt_cost


@dataclass(frozen=True)
class FutuBalanceSnapshot:
    """Authoritative observe-only per-currency cash plus the MMF balance."""

    cash_by_currency: Dict[str, Optional[float]] | None = None
    mmf: Optional[float] = None
    source: str = "futu"
    account_id: Optional[int] = None
    profile_fingerprint: Optional[str] = None
    cash_source_fields: Dict[str, str] | None = None
    cash_present_by_currency: Dict[str, bool] | None = None
    mmf_source_field: Optional[str] = None
    mmf_present: bool = False
    source_snapshot_id: Optional[str] = None
    observed_at_utc: Optional[str] = None
    cash_read_started_at: Optional[str] = None
    account_fingerprint: Optional[str] = None
    trd_env: Optional[str] = None
    trd_market: Optional[str] = None
    refresh_cache: bool = True
    account_verified: bool = False
    pagination_complete: bool = False
    pending_asset: Optional[float] = None
    pending_asset_currency: Optional[str] = None
    account_assets: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class FutuPositionSnapshot:
    """One raw Futu position with its quote security classification."""

    asset_id: str
    asset_name: str
    security_type: str
    quantity: Optional[float]
    average_cost: Optional[float]
    currency: str
    market: str
    position_side: str = "N/A"
    raw_code: str = ""
    currency_explicit: bool = True
    contract_multiplier: Optional[int] = None
    trade_activity: dict[str, Any] = field(default_factory=dict)
    # Explicit reliable application-source signal; not an OpenD SDK field.
    known_cost_adjustment: bool = False
    quantity_fact: ProviderNumericFact = field(init=False, repr=False)
    average_cost_fact: ProviderNumericFact = field(init=False, repr=False)
    currency_valid: bool = field(init=False, repr=False)

    def __post_init__(self) -> None:
        quantity_fact = ProviderNumericFact.parse(self.quantity)
        average_cost_fact = ProviderNumericFact.parse(self.average_cost)
        market = str(self.market or "").strip().upper()
        raw_currency = (
            ""
            if self.currency is None
            else str(self.currency).strip().upper()
        )
        normalized_currency = _normalize_currency(raw_currency, market)
        currency_explicit = bool(
            self.currency_explicit
            and raw_currency
            and raw_currency != "N/A"
        )
        object.__setattr__(self, "asset_id", str(self.asset_id or "").strip())
        object.__setattr__(self, "asset_name", str(self.asset_name or "").strip())
        object.__setattr__(
            self,
            "security_type",
            str(self.security_type or "").strip().upper(),
        )
        object.__setattr__(self, "quantity", quantity_fact.value)
        object.__setattr__(self, "average_cost", average_cost_fact.value)
        object.__setattr__(self, "currency", normalized_currency)
        object.__setattr__(self, "currency_explicit", currency_explicit)
        object.__setattr__(
            self,
            "currency_valid",
            bool(currency_explicit and _valid_currency(normalized_currency)),
        )
        object.__setattr__(self, "market", market)
        object.__setattr__(
            self,
            "position_side",
            str(self.position_side or "").strip().upper(),
        )
        object.__setattr__(self, "raw_code", str(self.raw_code or "").strip())
        object.__setattr__(self, "quantity_fact", quantity_fact)
        object.__setattr__(self, "average_cost_fact", average_cost_fact)

    @property
    def exact_quantity(self) -> Optional[Decimal]:
        return self.quantity_fact.decimal_value if self.quantity_fact.decimal_value is not None else (Decimal(str(self.quantity)) if self.quantity is not None else None)

    @property
    def exact_average_cost(self) -> Optional[Decimal]:
        return self.average_cost_fact.decimal_value if self.average_cost_fact.decimal_value is not None else (Decimal(str(self.average_cost)) if self.average_cost is not None else None)


@dataclass(frozen=True)
class FutuPortfolioSnapshot:
    """Complete positions, MMF, and observe-only cash snapshot."""

    cash_by_currency: Dict[str, Optional[float]] | None = None
    mmf: Optional[float] = None
    positions: tuple[FutuPositionSnapshot, ...] = ()
    complete_option_markets: frozenset[str] = frozenset()
    source: str = "futu"
    account_id: Optional[int] = None
    profile_fingerprint: Optional[str] = None
    cash_source_fields: Dict[str, str] | None = None
    cash_present_by_currency: Dict[str, bool] | None = None
    mmf_source_field: Optional[str] = None
    mmf_present: bool = False
    source_snapshot_id: Optional[str] = None
    observed_at_utc: Optional[str] = None
    cash_read_started_at: Optional[str] = None
    account_fingerprint: Optional[str] = None
    trd_env: Optional[str] = None
    trd_market: Optional[str] = None
    refresh_cache: bool = True
    account_verified: bool = False
    pagination_complete: bool = False
    pending_asset: Optional[float] = None
    pending_asset_currency: Optional[str] = None
    account_assets: Optional[dict[str, Any]] = None


class FutuBalanceProvider(Protocol):
    def fetch_balances(self) -> FutuBalanceSnapshot:
        """Return absolute Futu cash observations and the MMF balance."""


class FutuPortfolioProvider(Protocol):
    def fetch_portfolio(self) -> FutuPortfolioSnapshot:
        """Return a complete Futu portfolio snapshot."""


@dataclass(frozen=True)
class FutuBalanceSyncItem:
    asset_id: str
    asset_name: str
    current: float
    target: float
    delta: float
    created: bool
    updated: bool
    fields_changed: bool
    field_updates: Dict[str, Any]
    projected_fields: Dict[str, Any]


@dataclass(frozen=True)
class FutuHoldingSyncItem:
    asset_id: str
    asset_name: str
    security_type: str
    action: str
    current_quantity: float
    target_quantity: float
    quantity_changed: bool
    current_avg_cost: Optional[float]
    target_avg_cost: Optional[float]
    cost_changed: bool
    cost_source: str
    currency: str


OPTION_SECURITY_TYPES = frozenset({"DRVT", "OPTION"})


class FutuOpenApiBalanceProvider:
    """Minimal Futu OpenAPI adapter.

    The ``futu`` SDK and Futu OpenD are optional runtime dependencies. Tests
    should inject a provider instead of constructing this adapter.
    """

    CASH_COLUMNS = {
        "CNY": "cn_cash",
        "USD": "us_cash",
        "HKD": "hk_cash",
    }
    MMF_COLUMNS = ("fund_assets",)

    def __init__(
        self,
        *,
        host: Optional[str] = None,
        port: Optional[int] = None,
        trd_env: Optional[str] = None,
        acc_id: Optional[int] = None,
        trd_market: Optional[str] = None,
        account_fingerprint: Optional[str] = None,
        verify_account: bool = False,
    ):
        self.host = host or config.get("futu.opend.host", "127.0.0.1")
        self.port = int(port if port is not None else (config.get_int("futu.opend.port", 11111) or 11111))
        self.trd_env = trd_env or config.get("futu.trd_env", "REAL")
        self.acc_id = int(acc_id) if acc_id is not None else config.get_int("futu.acc_id")
        self.trd_market = trd_market or config.get("futu.trd_market", "HK")
        self.verify_account = verify_account
        self.account_fingerprint = account_fingerprint or (
            f"sha256:{hashlib.sha256(str(self.acc_id).encode()).hexdigest()}"
            if self.acc_id is not None
            else None
        )

    @classmethod
    def from_account(cls, account: str) -> "FutuOpenApiBalanceProvider":
        settings = config.get_futu_profile(account)
        return cls(
            host=settings["host"],
            port=settings["port"],
            acc_id=settings["acc_id"],
            trd_env=settings["trd_env"],
            trd_market=settings["trd_market"],
            verify_account=True,
        )

    @property
    def profile_fingerprint(self) -> str:
        payload = {
            "host": self.host,
            "port": self.port,
            "acc_id": self.acc_id,
            "trd_env": self.trd_env,
            "trd_market": self.trd_market,
        }
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"

    def discover_accounts(self) -> dict[str, Any]:
        """Return only the OpenD authority fields needed for explicit mapping."""
        futu_sdk = self._import_sdk()
        ctx = self._open_trade_context(futu_sdk)
        try:
            query = getattr(ctx, "get_acc_list", None)
            if not callable(query):
                raise RuntimeError("Futu account list query is unavailable")
            ret, data = query()
            self._ensure_ok(futu_sdk, ret, data, "get_acc_list")
            rows = _rows(data)
        finally:
            self._close(ctx)

        if not rows:
            raise RuntimeError("Futu account list is empty")

        accounts: list[dict[str, Any]] = []
        seen_acc_ids: set[int] = set()
        for row in rows:
            acc_id = _optional_int(row.get("acc_id"))
            trd_env = str(row.get("trd_env") or "").strip().upper()
            if acc_id is None or acc_id <= 0 or not trd_env:
                raise RuntimeError("Futu account list contains incomplete authority fields")
            if acc_id in seen_acc_ids:
                raise RuntimeError("Futu account list contains duplicate account IDs")
            seen_acc_ids.add(acc_id)
            account = {
                "acc_id": acc_id,
                "account_fingerprint": (
                    f"sha256:{hashlib.sha256(str(acc_id).encode()).hexdigest()}"
                ),
                "trd_env": trd_env,
                "trd_market": str(self.trd_market).upper(),
            }
            accounts.append(account)

        return {
            "success": True,
            "read_only": True,
            "contains_sensitive_identifiers": True,
            "do_not_log_or_commit": True,
            "observed_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "trd_market": str(self.trd_market).upper(),
            "accounts": sorted(accounts, key=lambda item: int(item["acc_id"])),
        }

    def fetch_mmf_cash_flows(self, clearing_date: str) -> list[dict[str, Any]]:
        """Read only the configured account's broker-classified MMF cash flows."""
        sdk = self._import_sdk()
        ctx = self._open_trade_context(sdk)
        try:
            self._verify_account_authority(sdk, ctx)
            ret, data = ctx.get_acc_cash_flow(
                clearing_date=clearing_date,
                trd_env=self._enum_value(sdk, "TrdEnv", self.trd_env),
                acc_id=self.acc_id,
            )
            self._ensure_ok(sdk, ret, data, "get_acc_cash_flow")
            return [
                row for row in _rows(data)
                if (str(row.get("cashflow_type", "")).strip().casefold(),
                    str(row.get("cashflow_direction", "")).strip().upper())
                in {
                    ("基金赎回", "IN"), ("基金贖回", "IN"), ("fund redemption", "IN"),
                    ("基金申购", "OUT"), ("基金申購", "OUT"), ("fund subscription", "OUT"),
                }
            ]
        finally:
            self._close(ctx)

    def fetch_balances(self) -> FutuBalanceSnapshot:
        futu_sdk = self._import_sdk()
        ctx = self._open_trade_context(futu_sdk)
        try:
            self._verify_account_authority(futu_sdk, ctx)
            cash_read_started_at = datetime.now(UTC).isoformat()
            row = self._fetch_accinfo_row(futu_sdk, ctx)
        finally:
            self._close(ctx)

        observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        pending_asset, pending_currency = self._pending_asset_from_row(row)
        return FutuBalanceSnapshot(
            pending_asset=pending_asset,
            pending_asset_currency=pending_currency,
            account_assets=self._account_assets_from_row(row),
            cash_by_currency=self._cash_balances_from_row(row),
            mmf=self._mmf_from_row(row),
            source="futu-openapi",
            account_id=self.acc_id,
            profile_fingerprint=self.profile_fingerprint,
            cash_source_fields=dict(self.CASH_COLUMNS),
            cash_present_by_currency=self._cash_presence_from_row(row),
            mmf_source_field="fund_assets" if "fund_assets" in row else None,
            mmf_present="fund_assets" in row and row.get("fund_assets") not in (None, "", "N/A"),
            source_snapshot_id=f"futu-{uuid.uuid4().hex}",
            observed_at_utc=observed_at,
            cash_read_started_at=cash_read_started_at,
            account_fingerprint=self.account_fingerprint,
            trd_env=self.trd_env,
            trd_market=self.trd_market,
            refresh_cache=True,
            account_verified=bool(self.verify_account),
            pagination_complete=True,
        )

    def fetch_portfolio(self) -> FutuPortfolioSnapshot:
        futu_sdk = self._import_sdk()
        trade_ctx = self._open_trade_context(futu_sdk)
        quote_ctx = None
        try:
            self._verify_account_authority(futu_sdk, trade_ctx)
            cash_read_started_at = datetime.now(UTC).isoformat()
            account_row = self._fetch_accinfo_row(futu_sdk, trade_ctx)
            position_rows = self._fetch_position_rows(futu_sdk, trade_ctx)
            if position_rows:
                quote_ctx = futu_sdk.OpenQuoteContext(host=self.host, port=self.port)
                security_types = self._fetch_security_types(futu_sdk, quote_ctx, position_rows)
                multiplier_by_code = self._fetch_option_multipliers(
                    futu_sdk, quote_ctx,
                    [code for code, kind in security_types.items() if kind in OPTION_SECURITY_TYPES],
                )
            else:
                security_types = {}
                multiplier_by_code = {}
            positions = tuple(
                self._position_snapshot(
                    row,
                    security_types.get(str(row.get("code") or "").strip()),
                    contract_multiplier=multiplier_by_code.get(str(row.get("code") or "").strip()),
                )
                for row in position_rows
            )
        finally:
            self._close(quote_ctx)
            self._close(trade_ctx)

        observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        pending_asset, pending_currency = self._pending_asset_from_row(account_row)
        return FutuPortfolioSnapshot(
            pending_asset=pending_asset,
            pending_asset_currency=pending_currency,
            account_assets=self._account_assets_from_row(account_row),
            cash_by_currency=self._cash_balances_from_row(account_row),
            mmf=self._mmf_from_row(account_row),
            positions=positions,
            complete_option_markets=frozenset({"HK", "US"}),
            source="futu-openapi",
            account_id=self.acc_id,
            profile_fingerprint=self.profile_fingerprint,
            cash_source_fields=dict(self.CASH_COLUMNS),
            cash_present_by_currency=self._cash_presence_from_row(account_row),
            mmf_source_field="fund_assets" if "fund_assets" in account_row else None,
            mmf_present="fund_assets" in account_row and account_row.get("fund_assets") not in (None, "", "N/A"),
            source_snapshot_id=f"futu-{uuid.uuid4().hex}",
            observed_at_utc=observed_at,
            cash_read_started_at=cash_read_started_at,
            account_fingerprint=self.account_fingerprint,
            trd_env=self.trd_env,
            trd_market=self.trd_market,
            refresh_cache=True,
            account_verified=bool(self.verify_account),
            pagination_complete=True,
        )

    @staticmethod
    def _import_sdk() -> Any:
        try:
            import futu as futu_sdk
        except ImportError as exc:
            try:
                import moomoo as futu_sdk
            except ImportError:
                raise RuntimeError("未安装 futu/moomoo SDK；请安装 Futu OpenAPI SDK 并启动 OpenD，或注入自定义 provider") from exc
        return futu_sdk

    def _fetch_cash_balances(self, futu_sdk: Any, ctx: Any) -> Dict[str, Optional[float]]:
        return self._cash_balances_from_row(self._fetch_accinfo_row(futu_sdk, ctx))

    def _fetch_mmf(self, futu_sdk: Any, ctx: Any) -> Optional[float]:
        return self._mmf_from_row(self._fetch_accinfo_row(futu_sdk, ctx))

    def _cash_balances_from_row(self, row: dict[str, Any]) -> Dict[str, Optional[float]]:
        return {
            currency: self._money_field(row, column, quantize=False)
            for currency, column in self.CASH_COLUMNS.items()
        }

    def _cash_presence_from_row(self, row: dict[str, Any]) -> Dict[str, bool]:
        return {
            currency: (
                column in row and row.get(column) not in (None, "", "N/A")
            )
            for currency, column in self.CASH_COLUMNS.items()
        }

    def _mmf_from_row(self, row: dict[str, Any]) -> Optional[float]:
        return self._money_field(row, "fund_assets", quantize=True)

    def _pending_asset_from_row(self, row: dict[str, Any]) -> tuple[Optional[float], Optional[str]]:
        currency = str(row.get("currency") or "").strip().upper()
        # Account aggregates are explicitly requested in CNH, just like MMF.
        if currency not in {"CNH", "CNY"}:
            raise RuntimeError("Futu account aggregate currency must be CNH/CNY")
        amount = self._money_field(row, "pending_asset", quantize=False)
        if amount is None or amount < 0:
            raise RuntimeError("Futu pending_asset is missing or negative")
        return amount, currency

    def _account_assets_from_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "currency": str(row.get("currency") or "").upper(),
            **{name: self._money_field(row, name, quantize=False) for name in (
                "cash", "fund_assets", "market_val", "pending_asset", "total_assets",
            )},
        }

    @staticmethod
    def _money_field(row: dict[str, Any], field: str, *, quantize: bool) -> Optional[float]:
        if field not in row or row.get(field) in (None, "", "N/A"):
            return None
        try:
            value = Decimal(str(row[field]))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise RuntimeError(f"Futu {field} is invalid") from exc
        if not value.is_finite():
            raise RuntimeError(f"Futu {field} is invalid")
        if quantize:
            value = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return float(value)

    def _verify_account_authority(self, futu_sdk: Any, ctx: Any) -> None:
        if not self.verify_account:
            return
        if self.acc_id is None:
            raise RuntimeError("explicit Futu acc_id is required")
        query = getattr(ctx, "get_acc_list", None)
        if not callable(query):
            raise RuntimeError("Futu account list query is unavailable")
        ret, data = query()
        self._ensure_ok(futu_sdk, ret, data, "get_acc_list")
        matches = [row for row in _rows(data) if _optional_int(row.get("acc_id")) == self.acc_id]
        if len(matches) != 1:
            raise RuntimeError("configured Futu account is not uniquely present")
        actual_env = str(matches[0].get("trd_env") or "").upper()
        if actual_env and actual_env != str(self.trd_env).upper():
            raise RuntimeError("configured Futu account environment mismatch")

    def _fetch_accinfo_row(self, futu_sdk: Any, ctx: Any) -> dict[str, Any]:
        if self.acc_id is None:
            raise ValueError(
                "Futu acc_id is required for authoritative cash observations"
            )
        kwargs = self._accinfo_kwargs(futu_sdk)
        ret, data = ctx.accinfo_query(**kwargs)
        self._ensure_ok(futu_sdk, ret, data, "accinfo_query")
        row = _first_row(data)
        if str(row.get("currency") or "").strip().upper() != "CNH":
            raise RuntimeError("Futu account summary must be explicitly denominated in CNH")
        return row

    def _fetch_position_rows(self, futu_sdk: Any, ctx: Any) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "trd_env": self._enum_value(futu_sdk, "TrdEnv", self.trd_env),
            "refresh_cache": True,
        }
        if self.acc_id is not None:
            kwargs["acc_id"] = self.acc_id
        currency_none = self._enum_value(futu_sdk, "Currency", "NONE")
        if currency_none is not None:
            kwargs["currency"] = currency_none
        try:
            ret, data = ctx.position_list_query(**kwargs)
        except TypeError:
            kwargs.pop("currency", None)
            ret, data = ctx.position_list_query(**kwargs)
        self._ensure_ok(futu_sdk, ret, data, "position_list_query")
        # OpenD returns a complete symbol-level account list when market,
        # security and strategy filters are omitted.
        if not isinstance(data, list) and not callable(getattr(data, "to_dict", None)):
            raise ValueError("invalid Futu account position list")
        return _rows(data)

    def _fetch_security_types(
        self,
        futu_sdk: Any,
        quote_ctx: Any,
        position_rows: Sequence[dict[str, Any]],
    ) -> dict[str, str]:
        codes_by_market: dict[str, list[str]] = {}
        for row in position_rows:
            raw_code = str(row.get("code") or "").strip()
            if not raw_code:
                continue
            market = _market_from_code(raw_code, row.get("position_market"))
            if not market:
                continue
            codes_by_market.setdefault(market, []).append(raw_code)

        result: dict[str, str] = {}
        for market, codes in codes_by_market.items():
            market_enum = self._enum_value(futu_sdk, "Market", market)
            security_none = self._enum_value(futu_sdk, "SecurityType", "NONE")
            ret, data = quote_ctx.get_stock_basicinfo(
                market=market_enum,
                stock_type=security_none,
                code_list=sorted(set(codes)),
            )
            self._ensure_ok(futu_sdk, ret, data, f"get_stock_basicinfo[{market}]")
            for row in _rows(data):
                code = str(row.get("code") or "").strip()
                if code:
                    result[code] = str(row.get("stock_type") or "N/A").upper()

        return result

    def _fetch_option_multipliers(
        self, futu_sdk: Any, quote_ctx: Any, codes: Sequence[str],
    ) -> dict[str, int]:
        if not codes:
            return {}
        ret, data = quote_ctx.get_market_snapshot(sorted(codes))
        self._ensure_ok(futu_sdk, ret, data, "get_market_snapshot[options]")
        expected = set(codes)
        multipliers: dict[str, int] = {}
        for row in _rows(data):
            code = str(row.get("code") or "").strip()
            fact = ProviderNumericFact.parse(row.get("option_contract_multiplier"))
            if code not in expected or code in multipliers:
                raise ValueError(f"unexpected or duplicate Futu option quote: {code}")
            if not fact.is_valid or fact.value <= 0 or not fact.value.is_integer():
                raise ValueError(f"invalid Futu option multiplier: {code}")
            multipliers[code] = int(fact.value)
        if set(multipliers) != expected:
            raise ValueError("incomplete Futu option multiplier response")
        return multipliers

    def _position_snapshot(
        self,
        row: dict[str, Any],
        security_type: Optional[str],
        *,
        contract_multiplier: Optional[int] = None,
    ) -> FutuPositionSnapshot:
        raw_code = str(row.get("code") or "").strip()
        market = _market_from_code(raw_code, row.get("position_market"))
        raw_currency_value = row.get("currency")
        raw_currency = (
            ""
            if raw_currency_value is None
            else str(raw_currency_value).strip().upper()
        )
        currency_explicit = bool(raw_currency and raw_currency != "N/A")
        return FutuPositionSnapshot(
            asset_id=raw_code if security_type in OPTION_SECURITY_TYPES else _normalize_futu_code(raw_code),
            asset_name=str(row.get("stock_name") or _normalize_futu_code(raw_code)),
            security_type=str(security_type or "N/A").upper(),
            quantity=row.get("qty"),
            average_cost=row.get("average_cost"),
            currency=row.get("currency"),
            market=market,
            position_side=str(row.get("position_side") or "N/A").upper(),
            raw_code=raw_code,
            currency_explicit=currency_explicit,
            contract_multiplier=contract_multiplier,
            trade_activity={key: row[key] for key in (
                'today_buy_qty', 'today_sell_qty', 'today_buy_val', 'today_sell_val', 'today_trd_val'
            ) if key in row},
        )

    def _open_trade_context(self, futu_sdk: Any) -> Any:
        kwargs = {"host": self.host, "port": self.port}
        trd_market = self._enum_value(futu_sdk, "TrdMarket", self.trd_market)
        if trd_market is not None:
            kwargs["filter_trdmarket"] = trd_market
        return futu_sdk.OpenSecTradeContext(**kwargs)

    def _accinfo_kwargs(self, futu_sdk: Any) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        kwargs["trd_env"] = self._enum_value(futu_sdk, "TrdEnv", self.trd_env)
        market = str(self.trd_market or "").strip().upper()
        if market not in {"HK", "US"}:
            raise ValueError(
                f"unsupported Futu trade market for account info query: {self.trd_market}"
            )
        # CNY-MMF stores RMB value; native cash columns retain their own currencies.
        kwargs["currency"] = self._enum_value(futu_sdk, "Currency", "CNH")
        kwargs["refresh_cache"] = True
        if self.acc_id is not None:
            kwargs["acc_id"] = self.acc_id
        return kwargs

    @staticmethod
    def _enum_value(futu_sdk: Any, enum_name: str, value: str) -> Any:
        enum_type = getattr(futu_sdk, enum_name, None)
        return getattr(enum_type, value, value) if enum_type is not None else value

    @staticmethod
    def _ensure_ok(futu_sdk: Any, ret: Any, data: Any, op: str) -> None:
        ok = getattr(futu_sdk, "RET_OK", 0)
        if ret != ok:
            raise RuntimeError(f"Futu {op} failed: {data}")

    @staticmethod
    def _close(ctx: Any) -> None:
        close = getattr(ctx, "close", None)
        if callable(close):
            close()


class FutuBalanceSyncService:
    MONEY_QUANT = Decimal("0.01")
    ELIGIBLE_SECURITY_TYPES = {"STOCK", "ETF"} | OPTION_SECURITY_TYPES
    STOCK_SYNC_ASSET_TYPES = {
        AssetType.A_STOCK,
        AssetType.HK_STOCK,
        AssetType.US_STOCK,
        AssetType.EXCHANGE_FUND,
    }
    LEGACY_ETF_ASSET_TYPES = {
        AssetType.CN_FUND,
        AssetType.HK_FUND,
        AssetType.US_FUND,
    }

    def __init__(
        self,
        storage: Any,
        provider: Optional[Any] = None,
        evidence_store: Optional[FutuSyncEvidenceStore] = None,
        reconciler: Optional[FutuSyncReconciler] = None,
        fx_loader: Optional[Any] = None,
    ):
        self.storage = storage
        self.provider = provider
        self.cash_service = CashService(storage)
        self.evidence_store = evidence_store or FutuSyncEvidenceStore()
        self.reconciler = reconciler or FutuSyncReconciler(storage)
        self.fx_loader = fx_loader or self._load_cash_fx

    @classmethod
    def quantize_money(cls, value: Any) -> float:
        return float(Decimal(str(value or 0)).quantize(cls.MONEY_QUANT, rounding=ROUND_HALF_UP))

    def sync_cash_and_mmf(
        self,
        *,
        account: str,
        broker: str = "富途",
        dry_run: bool = False,
        cash_balance: Optional[float] = None,
        mmf_balance: Optional[float] = None,
        sync_run_id: Optional[str] = None,
    ) -> dict[str, Any]:
        resolved_run_id = sync_run_id or f"futu-sync-{uuid.uuid4().hex}"
        with process_lock(account_lock_key(account)):
            source_requested = cash_balance is None and mmf_balance is None
            try:
                if source_requested and broker == "富途":
                    self._recover_cash_write(account=account, dry_run=dry_run)
                snapshot = (
                    FutuBalanceSnapshot(
                        cash_by_currency={
                            "CNY": cash_balance,
                            "USD": None,
                            "HKD": None,
                        },
                        mmf=mmf_balance,
                        source="manual-observation",
                    )
                    if not source_requested
                    else self._fetch_balances(account)
                )
            except Exception as exc:
                failure = self._failure(account, broker, dry_run, str(exc))
                if source_requested and not dry_run and self.provider is None:
                    return self._persist_failed_attempt(
                        failure,
                        account=account,
                        sync_run_id=resolved_run_id,
                        reason_code="FUTU_SOURCE_QUERY_FAILED",
                        phase="source_query",
                    )
                return failure
            try:
                self._validate_authoritative_balances(snapshot)
            except Exception as exc:
                failure = self._failure(account, broker, dry_run, str(exc))
                if snapshot.source == "futu-openapi" and not dry_run:
                    return self._persist_failed_attempt(
                        failure,
                        account=account,
                        sync_run_id=resolved_run_id,
                        reason_code="FUTU_SOURCE_VALIDATION_FAILED",
                        phase="source_validation",
                        snapshot=snapshot,
                    )
                return failure

            result = self._sync_cash_snapshot(
                snapshot,
                account=account,
                broker=broker,
                dry_run=dry_run,
            )
            result["sync_run_id"] = resolved_run_id
            self._attach_reconciliation(
                snapshot,
                result,
                account=account,
                broker=broker,
                balances_only=True,
            )
            return self._persist_receipt_if_required(snapshot, result)

    def observe_portfolio(self, *, account: str) -> FutuPortfolioSnapshot:
        """Return one fresh, validated portfolio observation without any write.

        Holdings validation consumes this contract. It deliberately bypasses
        sync diffing, process locks, evidence persistence, and receipt delivery.
        """

        snapshot = self._fetch_portfolio(account)
        self._validate_authoritative_balances(snapshot)
        self._validate_authoritative_positions(snapshot)
        return snapshot

    def sync_portfolio(
        self,
        *,
        account: str,
        broker: str = "富途",
        dry_run: bool = True,
        confirm: bool = False,
        allow_empty_stock_snapshot: bool = False,
        sync_run_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if not dry_run and not confirm:
            return self._failure(account, broker, dry_run, "Futu holdings write requires confirm=True")
        if allow_empty_stock_snapshot and not confirm:
            return self._failure(account, broker, dry_run, "allow-empty-stock-snapshot requires confirm=True")

        resolved_run_id = sync_run_id or f"futu-sync-{uuid.uuid4().hex}"
        with process_lock(account_lock_key(account)):
            snapshot = None
            try:
                if broker == "富途":
                    self._recover_cash_write(account=account, dry_run=dry_run)
                snapshot = self._fetch_portfolio(account)
                self._validate_authoritative_balances(snapshot)
                self._validate_authoritative_positions(snapshot)
            except Exception as exc:
                failure = self._failure(account, broker, dry_run, str(exc))
                if not dry_run and (
                    self.provider is None
                    or getattr(snapshot, "source", None) == "futu-openapi"
                ):
                    return self._persist_failed_attempt(
                        failure,
                        account=account,
                        sync_run_id=resolved_run_id,
                        reason_code=(
                            "FUTU_SOURCE_QUERY_FAILED"
                            if snapshot is None
                            else "FUTU_SOURCE_VALIDATION_FAILED"
                        ),
                        phase="source_query" if snapshot is None else "source_validation",
                        snapshot=snapshot,
                    )
                return failure

            try:
                snapshot = self._resolve_position_costs(snapshot, account=account, broker=broker)
                exact_targets: list[FutuPositionTarget] = []
                items, replacements = self._build_position_diff(
                    snapshot.positions,
                    account=account,
                    broker=broker,
                    allow_empty_stock_snapshot=allow_empty_stock_snapshot,
                    option_markets=snapshot.complete_option_markets,
                    exact_targets=exact_targets,
                )
            except Exception as exc:
                failure = self._failure(account, broker, dry_run, str(exc))
                if isinstance(exc, HoldingMutationConflictError):
                    failure.update(conflict=True, conflict_code='HOLDING_MUTATION_CONFLICT')
                if snapshot.source == "futu-openapi" and not dry_run:
                    return self._persist_failed_attempt(
                        failure,
                        account=account,
                        sync_run_id=resolved_run_id,
                        reason_code="FUTU_POSITION_DIFF_INVALID",
                        phase="position_diff",
                        snapshot=snapshot,
                        stages={
                            "positions": {
                                "status": "failed",
                                "partial_write_possible": False,
                            },
                            "securities_cash": {
                                "status": "not_run",
                                "partial_write_possible": False,
                            },
                            "fund_mmf": {
                                "status": "not_run",
                                "partial_write_possible": False,
                            },
                        },
                    )
                return failure

            summary = {
                "created": sum(item.action == "create" for item in items),
                "updated": sum(item.action == "update" for item in items),
                "zeroed": sum(item.action == "zero" for item in items),
                "unchanged": sum(item.action == "unchanged" for item in items),
                "quantity_changed": sum(item.quantity_changed for item in items),
                "cost_changed": sum(item.cost_changed for item in items),
            }
            write_stage = "positions"
            stages = {
                "positions": {"status": "started", "partial_write_possible": False},
                "securities_cash": {"status": "pending", "partial_write_possible": False},
                "fund_mmf": {"status": "pending", "partial_write_possible": False},
            }
            position_read_started = False
            try:
                if not dry_run and replacements:
                    self.storage.upsert_holdings_bulk(replacements, mode="replace")
                if not dry_run and snapshot.source == 'futu-openapi':
                    position_read_started = True
                    self._verify_position_costs(exact_targets, account=account, broker=broker)
                stages["positions"]["status"] = "succeeded"

                write_stage = "cash_mmf"
                cash_result = self._sync_cash_snapshot(
                    FutuBalanceSnapshot(
                        cash_by_currency=snapshot.cash_by_currency,
                        mmf=snapshot.mmf,
                        pending_asset=snapshot.pending_asset,
                        pending_asset_currency=snapshot.pending_asset_currency,
                        account_assets=snapshot.account_assets,
                        source=snapshot.source,
                        account_id=snapshot.account_id,
                        profile_fingerprint=snapshot.profile_fingerprint,
                        cash_source_fields=snapshot.cash_source_fields,
                        cash_present_by_currency=(
                            snapshot.cash_present_by_currency
                        ),
                        mmf_source_field=snapshot.mmf_source_field,
                        mmf_present=snapshot.mmf_present,
                        source_snapshot_id=snapshot.source_snapshot_id,
                        observed_at_utc=snapshot.observed_at_utc,
                        cash_read_started_at=snapshot.cash_read_started_at,
                        account_fingerprint=snapshot.account_fingerprint,
                        trd_env=snapshot.trd_env,
                        trd_market=snapshot.trd_market,
                        refresh_cache=snapshot.refresh_cache,
                        account_verified=snapshot.account_verified,
                        pagination_complete=snapshot.pagination_complete,
                    ),
                    account=account,
                    broker=broker,
                    dry_run=dry_run,
                )
            except Exception as exc:
                stages["positions"]["status"] = (
                    "failed" if write_stage == "positions" else stages["positions"]["status"]
                )
                if write_stage != "positions":
                    stages["securities_cash"]["status"] = "failed"
                failure = self._failure(account, broker, dry_run, str(exc))
                failure.update({
                    "write_stage": write_stage,
                    "partial_write_possible": not dry_run,
                    "sync_run_id": resolved_run_id,
                    "source_snapshot_id": snapshot.source_snapshot_id,
                    "source_metadata": self._public_source_metadata(snapshot),
                    "stages": stages,
                    "positions": [item.__dict__ for item in items],
                    "summary": summary,
                })
                if getattr(exc, 'field', None) == 'avg_cost':
                    failure['error'] = f"{getattr(exc, 'code', 'INVALID_COST')}: avg_cost violates the exact numeric domain"
                if (write_stage == "positions" and getattr(self.storage, 'backend_name', None) == 'sqlite'
                        and getattr(exc, 'holdings_batch_rolled_back', False)):
                    failure['positions_transaction_rolled_back'] = True
                    failure['partial_write_possible'] = False
                    stages['positions']['rollback_confirmed'] = True
                if isinstance(exc, HoldingMutationConflictError):
                    failure["conflict"] = True
                    failure["conflict_code"] = (
                        "LOSSY_PRECISION_OVERWRITE"
                        if "lossy float overwrite" in str(exc).lower()
                        else "HOLDING_MUTATION_CONFLICT"
                    )
                    if write_stage == "positions":
                        failure["partial_write_possible"] = False
                self._attach_reconciliation(snapshot, failure, account=account, broker=broker)
                self._record_position_proof_failure(
                    exc, failure, unavailable=write_stage == 'positions' and position_read_started)
                return self._persist_receipt_if_required(snapshot, failure)

            stages["securities_cash"] = dict(cash_result["stages"]["securities_cash"])
            stages["fund_mmf"] = dict(cash_result["stages"]["fund_mmf"])
            if "pending_asset" in cash_result["stages"]:
                stages["pending_asset"] = dict(cash_result["stages"]["pending_asset"])
            result = {
                "success": bool(cash_result.get("success")),
                "status": "dry_run" if dry_run else "written",
                "account": account,
                "broker": broker,
                "dry_run": dry_run,
                "source": snapshot.source,
                "source_snapshot_id": snapshot.source_snapshot_id,
                "sync_run_id": resolved_run_id,
                "source_metadata": self._public_source_metadata(snapshot),
                "stages": stages,
                "partial_write_possible": any(
                    stage["status"] == "failed" and not dry_run
                    for stage in stages.values()
                ),
                "cash_mmf": cash_result,
                "positions": [item.__dict__ for item in items],
                "summary": summary,
            }
            if not result["success"]:
                result["write_stage"] = "cash_mmf"
            self._attach_reconciliation(snapshot, result, account=account, broker=broker)
            if result["success"] and snapshot.source == "futu-openapi" and not dry_run:
                position_proof_complete = False
                try:
                    fresh = self.storage.get_holdings_fresh(account=account, include_empty=True)
                    self._verify_position_costs(exact_targets, account=account, broker=broker, fresh=fresh)
                    position_proof_complete = True
                    actual = {holding.asset_id: holding for holding in fresh if holding.broker == broker}
                    proof = self.evidence_store.cash_write(account)
                    stored_cash = actual.get(CASH_ASSET_ID)
                    stored_mmf = actual.get(MMF_ASSET_ID)
                    if (
                        not proof or proof.get("snapshot_id") != snapshot.source_snapshot_id
                        or proof.get("status") != "verified"
                        or not self._cash_matches(stored_cash, account=account, target=proof["target"])
                        or stored_cash.record_id != proof["record_id"]
                        or stored_mmf is None or stored_mmf.asset_type != AssetType.MMF
                        or stored_mmf.currency != "CNY" or stored_mmf.quantity != snapshot.mmf
                    ):
                        raise ValueError("Futu CASH/MMF readback changed before final reconciliation")
                    stored_pending = actual.get(FUTU_PENDING_ASSET_ID)
                    if (stored_pending is None or stored_pending.asset_type != AssetType.OTHER
                            or stored_pending.currency != "CNY"
                            or stored_pending.quantity != self.quantize_money(snapshot.pending_asset)):
                        raise ValueError("Futu pending_asset readback mismatch")
                    result["holdings_digest"] = futu_holdings_digest(fresh)
                except Exception as exc:
                    result.update(success=False, quality_status="untrusted", error=str(exc), partial_write_possible=True)
                    result['write_stage'] = 'final_readback'
                    result['stages']['final_readback'] = dict(status='failed', partial_write_possible=True)
                    self._record_position_proof_failure(exc, result, unavailable=not position_proof_complete)
            return self._persist_receipt_if_required(snapshot, result)

    @staticmethod
    def _load_cash_fx() -> tuple[dict, dict]:
        import requests

        from src.pricing.fx import FxRateService

        with requests.Session() as session:
            return FxRateService(session).fetch_exchange_rates_with_evidence()

    def _cash_target(self, snapshot: FutuBalanceSnapshot) -> tuple[float, dict[str, Any]]:
        rates, evidence = self.fx_loader()
        observed = datetime.fromisoformat(str(evidence["observed_at_utc"]))
        age = datetime.now(UTC) - observed
        if not timedelta(0) <= age <= timedelta(hours=24) or evidence.get("is_stale"):
            raise ValueError("Futu cash FX is stale or invalid")
        for pair in ("USDCNY", "HKDCNY"):
            if not evidence.get("sources", {}).get(pair):
                raise ValueError(f"Futu cash FX source missing: {pair}")
        balances = snapshot.cash_by_currency
        target = (
            _decimal(balances["CNY"])
            + _decimal(balances["USD"]) * positive_finite_decimal(rates["USDCNY"], "USDCNY")
            + _decimal(balances["HKD"]) * positive_finite_decimal(rates["HKDCNY"], "HKDCNY")
        )
        return self.quantize_money(target), {**evidence, "rates": dict(rates)}

    @staticmethod
    def _cash_matches(holding: Optional[Holding], *, account: str, target: float) -> bool:
        return (
            holding is not None and holding.account == account and holding.broker == "富途"
            and holding.asset_id == CASH_ASSET_ID and holding.asset_type == AssetType.CASH
            and holding.currency == "CNY" and holding.quantity == target
        )

    def _recover_cash_write(self, *, account: str, dry_run: bool) -> None:
        if dry_run:
            return
        proof = self.evidence_store.cash_write(account)
        if not proof or proof.get("status") != "prepared":
            return
        stored = self.storage.get_holding_fresh(CASH_ASSET_ID, account, "富途")
        if self._cash_matches(stored, account=account, target=proof["target"]) and (
            proof.get("previous_record_id") in {None, stored.record_id}
        ):
            self.evidence_store.save_cash_write(
                account, {**proof, "status": "verified", "record_id": stored.record_id},
            )

    def _sync_aggregate_cash(
        self, snapshot: FutuBalanceSnapshot, *, account: str, dry_run: bool,
    ) -> dict[str, Any]:
        target, fx = self._cash_target(snapshot)
        current = self.storage.get_holding_fresh(CASH_ASSET_ID, account, "富途")
        proof = {
            "account": account, "broker": "富途", "asset_id": CASH_ASSET_ID,
            "snapshot_id": snapshot.source_snapshot_id,
            "observed_at_utc": snapshot.observed_at_utc,
            "cash_read_started_at": snapshot.cash_read_started_at,
            "target": target, "fx": fx, "balances": snapshot.cash_by_currency,
            "fund_assets": snapshot.mmf,
            "previous_quantity": current.quantity if current else None,
            "previous_record_id": current.record_id if current else None,
            "status": "prepared",
        }
        if not dry_run:
            self.evidence_store.save_cash_write(account, proof)
        result = self.cash_service.sync_futu_cash(
            account=account, target=target, dry_run=dry_run, base=current,
        )
        if not dry_run:
            readback = self.storage.get_holding_fresh(CASH_ASSET_ID, account, "富途")
            if not self._cash_matches(readback, account=account, target=target):
                raise RuntimeError("Futu aggregate cash readback mismatch")
            self.evidence_store.save_cash_write(
                account, {**proof, "status": "verified", "record_id": readback.record_id},
            )
        return result

    def _sync_cash_snapshot(
        self,
        snapshot: FutuBalanceSnapshot,
        *,
        account: str,
        broker: str,
        dry_run: bool,
    ) -> dict[str, Any]:
        items = []
        cash_result = None
        writes_cash = snapshot.source == "futu-openapi"
        stages = {
            "securities_cash": {
                "status": "started",
                "mode": "writeback" if writes_cash else "observe_only",
                "partial_write_possible": False,
            },
            "fund_mmf": {
                "status": "not_run",
                "partial_write_possible": False,
            },
        }
        if snapshot.pending_asset is not None:
            stages["pending_asset"] = {
                "status": "not_run",
                "partial_write_possible": False,
            }
        stage = "securities_cash"
        try:
            if writes_cash:
                if broker != "富途":
                    raise ValueError("Futu cash writeback requires the mapped Futu broker")
                cash_result = self._sync_aggregate_cash(snapshot, account=account, dry_run=dry_run)
            stages["securities_cash"]["status"] = "succeeded"
            stage = "fund_mmf"
            stages[stage]["status"] = "started"
            items.extend(self._sync_asset(
                account=account,
                broker=broker,
                asset_id=MMF_ASSET_ID,
                asset_name="货币基金",
                asset_type=AssetType.MMF,
                target=snapshot.mmf,
                dry_run=dry_run,
            ))
            stages["fund_mmf"]["status"] = "succeeded"
            if snapshot.pending_asset is not None:
                stage = "pending_asset"
                stages[stage]["status"] = "started"
                items.extend(self._sync_asset(
                    account=account, broker=broker, asset_id=FUTU_PENDING_ASSET_ID,
                    asset_name="富途在途资产", asset_type=AssetType.OTHER,
                    target=snapshot.pending_asset, dry_run=dry_run,
                ))
                stages[stage]["status"] = "succeeded"
        except Exception as exc:
            stages[stage].update({
                "status": "failed",
                "partial_write_possible": not dry_run,
                "reason_code": {"fund_mmf": "FUND_MMF_WRITE_FAILED", "pending_asset": "FUTU_PENDING_ASSET_WRITE_FAILED"}.get(stage, "FUTU_CASH_WRITE_FAILED"),
            })
            return {
                "success": False,
                "account": account,
                "broker": broker,
                "dry_run": dry_run,
                "source": snapshot.source,
                "source_snapshot_id": snapshot.source_snapshot_id,
                "source_metadata": self._public_source_metadata(snapshot),
                "stages": stages,
                "partial_write_possible": not dry_run,
                "cash_mode": "writeback" if writes_cash else "observe_only",
                "cash_write": cash_result,
                "items": [item.__dict__ for item in items],
                "error": str(exc),
            }
        return {
            "success": True,
            "account": account,
            "broker": broker,
            "dry_run": dry_run,
            "source": snapshot.source,
            "source_snapshot_id": snapshot.source_snapshot_id,
            "source_metadata": self._public_source_metadata(snapshot),
            "stages": stages,
            "cash_mode": "writeback" if writes_cash else "observe_only",
            "cash_write": cash_result,
            "cash_observations": dict(snapshot.cash_by_currency or {}),
            "account_id": snapshot.account_id,
            "profile_fingerprint": snapshot.profile_fingerprint,
            "items": [item.__dict__ for item in items],
            "updated": sum(1 for item in items if item.updated),
            "created": sum(1 for item in items if item.created),
        }

    def _persist_receipt_if_required(self, snapshot: Any, result: dict[str, Any]) -> dict[str, Any]:
        result['cost_basis_exception_count'] = len(getattr(snapshot, 'cost_basis_decisions', ()))
        if snapshot.source != "futu-openapi" or result.get("dry_run"):
            return result
        receipt = {
            "schema_version": "pm.futu_sync_receipt.v1",
            "sync_run_id": result["sync_run_id"],
            "account": result["account"],
            "source_snapshot_id": snapshot.source_snapshot_id,
            "source_metadata": self._public_source_metadata(snapshot),
            "stages": result.get("stages", {}),
            "success": bool(result.get("success")),
            "partial_write_possible": bool(result.get("partial_write_possible")),
            "reconciliation": result.get("reconciliation"),
            "cash_write": self.evidence_store.cash_write(result["account"]),
            "holdings_digest": result.get("holdings_digest"),
            "positions_transaction_rolled_back": result.get('positions_transaction_rolled_back', False),
            "cost_basis_decisions": list(getattr(snapshot, 'cost_basis_decisions', ())),
            **(
                {"holdings_digest_version": FUTU_HOLDINGS_DIGEST_VERSION}
                if result.get("holdings_digest")
                else {}
            ),
        }
        try:
            refs = self.evidence_store.save(result["account"], result["sync_run_id"], receipt)
        except Exception:
            was_successful = result.get('success')
            result["success"] = False
            result['partial_write_possible'] = not result.get('dry_run', True) and not result.get('positions_transaction_rolled_back', False)
            result["quality_status"] = "untrusted"
            result["receipt_persisted"] = False
            result["receipt_reason_code"] = "SYNC_RECEIPT_PERSIST_FAILED"
            if was_successful:
                result['write_stage'] = 'receipt'
                result.setdefault('stages', {})['receipt'] = dict(status='failed', partial_write_possible=True)
            return result
        result["receipt_persisted"] = True
        result["receipt_refs"] = refs
        if result.get("success") and getattr(self.storage, "backend_name", None) == "sqlite":
            accounts_repo = getattr(self.storage, "accounts", None)
            if accounts_repo is not None and callable(getattr(accounts_repo, "update_account", None)):
                observed_ts = (
                    str(getattr(snapshot, "observed_at_utc", None) or "").strip()
                    or datetime.now(UTC).isoformat().replace("+00:00", "Z")
                )
                try:
                    if accounts_repo.get_account(result["account"]) is not None:
                        accounts_repo.update_account(
                            result["account"],
                            online_sync_at_utc=observed_ts,
                            actor="futu_sync",
                            reason=f"futu_sync:{result['sync_run_id']}",
                        )
                except Exception:
                    pass
        return result

    def _persist_failed_attempt(
        self,
        result: dict[str, Any],
        *,
        account: str,
        sync_run_id: str,
        reason_code: str,
        phase: str,
        snapshot: Any | None = None,
        stages: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        result['cost_basis_exception_count'] = len(getattr(snapshot, 'cost_basis_decisions', ()))
        attempted_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        if snapshot is not None:
            try:
                source_metadata = self._public_source_metadata(snapshot)
            except Exception:
                source_metadata = {
                    "provider": "futu-openapi",
                    "observed_at_utc": attempted_at,
                    "evidence_complete": False,
                }
        else:
            source_metadata = {
                "provider": "futu-openapi",
                "observed_at_utc": attempted_at,
                "evidence_complete": False,
            }
        receipt = {
            "schema_version": "pm.futu_sync_receipt.v1",
            "sync_run_id": sync_run_id,
            "account": account,
            "source_snapshot_id": getattr(snapshot, "source_snapshot_id", None),
            "source_metadata": source_metadata,
            "stages": stages or {
                "source": {
                    "status": "failed",
                    "partial_write_possible": False,
                },
            },
            "success": False,
            "partial_write_possible": False,
            "reconciliation": None,
            "cost_basis_decisions": list(getattr(snapshot, 'cost_basis_decisions', ())),
            "failure": {
                "reason_code": reason_code,
                "phase": phase,
            },
        }
        result.update(
            {
                "sync_run_id": sync_run_id,
                "source_snapshot_id": receipt["source_snapshot_id"],
                "source_metadata": source_metadata,
                "stages": receipt["stages"],
                "partial_write_possible": False,
                "failure_reason_code": reason_code,
            }
        )
        try:
            refs = self.evidence_store.save(account, sync_run_id, receipt)
        except Exception:
            result["quality_status"] = "untrusted"
            result["receipt_persisted"] = False
            result["receipt_reason_code"] = "SYNC_RECEIPT_PERSIST_FAILED"
            return result
        result["receipt_persisted"] = True
        result["receipt_refs"] = refs
        return result

    def _attach_reconciliation(
        self,
        snapshot: Any,
        result: dict[str, Any],
        *,
        account: str,
        broker: str,
        balances_only: bool = False,
    ) -> None:
        if snapshot.source != "futu-openapi" or result.get("dry_run"):
            return
        try:
            reconcile = (
                self.reconciler.reconcile_balances(snapshot, account=account, broker=broker)
                if balances_only
                else self.reconciler.reconcile(snapshot, account=account, broker=broker)
            )
        except Exception:
            reconcile = {
                "status": "unavailable",
                "reason_code": "REPOSITORY_READBACK_FAILED",
                "datasets": {},
            }
        adopted = {item['asset_id'] for item in getattr(snapshot, 'cost_basis_decisions', ())}
        for difference in ((reconcile.get('datasets') or {}).get('pm.cost_basis') or {}).get('differences', ()):
            if (difference.get('identity') or {}).get('asset_id') in adopted:
                difference.pop('actual', None)
                difference.pop('requested', None)
        result["reconciliation"] = reconcile
        if reconcile["status"] != "trusted":
            result["quality_status"] = reconcile["status"]
            datasets = dict(reconcile.get("datasets") or {})
            replica_untrusted = any(
                verdict.get("status") != "trusted"
                for dataset_id, verdict in datasets.items()
                if dataset_id != "pm.cash_aggregate" or result.get("stages", {}).get("securities_cash", {}).get("mode") == "writeback"
            )
            if replica_untrusted or not datasets:
                was_successful = result.get('success')
                result["success"] = False
                if was_successful:
                    result['write_stage'] = 'reconciliation'
                    result.setdefault('stages', {})['reconciliation'] = dict(status='failed', partial_write_possible=True)
                if not result.get('positions_transaction_rolled_back') and not result.get('conflict'):
                    result['partial_write_possible'] = not result.get('dry_run', True)

    @staticmethod
    def _validate_authoritative_balances(snapshot: Any) -> None:
        if snapshot.source != "futu-openapi":
            return
        expected_fields = dict(FutuOpenApiBalanceProvider.CASH_COLUMNS)
        balances = dict(snapshot.cash_by_currency or {})
        source_fields = dict(snapshot.cash_source_fields or {})
        presence = dict(snapshot.cash_present_by_currency or {})
        if source_fields != expected_fields:
            raise RuntimeError(
                "authoritative Futu per-currency cash field evidence is invalid"
            )
        missing = [
            currency
            for currency in expected_fields
            if not presence.get(currency) or balances.get(currency) is None
        ]
        if missing:
            raise RuntimeError(
                "authoritative Futu per-currency cash fields are missing: "
                + ", ".join(missing)
            )
        if not snapshot.mmf_present or snapshot.mmf_source_field != "fund_assets" or snapshot.mmf is None:
            raise RuntimeError("authoritative Futu fund_assets field is missing")
        pending = ProviderNumericFact.parse(snapshot.pending_asset)
        if (pending.state != ProviderValueState.VALID or pending.value < 0
                or snapshot.pending_asset_currency not in {"CNH", "CNY"}):
            raise RuntimeError("authoritative Futu pending_asset or reporting currency is invalid")
        if str(snapshot.trd_env).upper() != "REAL":
            raise RuntimeError("Futu trading environment must be REAL")
        if snapshot.account_id is None:
            raise RuntimeError("Futu account ID evidence is missing")
        if not snapshot.profile_fingerprint:
            raise RuntimeError("Futu profile fingerprint is missing")
        if not snapshot.account_fingerprint:
            raise RuntimeError("Futu account fingerprint is missing")
        expected_account_fingerprint = (
            "sha256:"
            + hashlib.sha256(str(snapshot.account_id).encode()).hexdigest()
        )
        if snapshot.account_fingerprint != expected_account_fingerprint:
            raise RuntimeError("Futu account fingerprint mismatch")
        if not snapshot.source_snapshot_id:
            raise RuntimeError("Futu source snapshot identity is missing")
        if not snapshot.observed_at_utc:
            raise RuntimeError("Futu snapshot observation time is missing")
        try:
            observed_at = datetime.fromisoformat(
                str(snapshot.observed_at_utc).replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise RuntimeError("Futu snapshot observation time is invalid") from exc
        if observed_at.tzinfo is None:
            raise RuntimeError("Futu snapshot observation time is invalid")
        if not snapshot.trd_market:
            raise RuntimeError("Futu trading market is missing")
        if snapshot.refresh_cache is not True:
            raise RuntimeError("Futu snapshot must use refresh_cache=True")
        if snapshot.account_verified is not True:
            raise RuntimeError("Futu account authority was not verified")
        if snapshot.pagination_complete is not True:
            raise RuntimeError("Futu snapshot pagination is incomplete")

    @classmethod
    def _validate_authoritative_positions(cls, snapshot: Any) -> None:
        """Validate the complete position slice before any holding diff exists."""

        positions = tuple(getattr(snapshot, "positions", ()) or ())
        errors: list[str] = []
        seen: set[str] = set()
        for index, position in enumerate(positions):
            if not isinstance(position, FutuPositionSnapshot):
                errors.append(f"row[{index}]=invalid_position_contract")
                continue
            subject = position.raw_code or position.asset_id or f"row[{index}]"
            if not position.asset_id or not position.raw_code:
                errors.append(f"{subject}:identity_missing")
            elif position.asset_id in seen:
                errors.append(f"{subject}:duplicate_normalized_identity")
            else:
                seen.add(position.asset_id)
            if position.quantity_fact.state != ProviderValueState.VALID:
                errors.append(
                    f"{subject}:quantity_{position.quantity_fact.state.value}"
                )
                continue
            quantity = float(position.quantity)
            if not position.market:
                errors.append(f"{subject}:market_missing")
            if not position.security_type or position.security_type == "N/A":
                errors.append(f"{subject}:security_type_missing")
                continue
            if position.security_type not in cls.ELIGIBLE_SECURITY_TYPES:
                continue
            if position.security_type in OPTION_SECURITY_TYPES:
                multiplier = position.contract_multiplier
                if (
                    position.asset_id != position.raw_code
                    or not position.raw_code.startswith(f"{position.market}.")
                    or position.market not in {"US", "HK"}
                    or (position.market, position.currency) not in {("US", "USD"), ("HK", "HKD")}
                    or not position.currency_valid
                    or type(multiplier) is not int or multiplier <= 0
                    or not quantity.is_integer()
                    or (quantity != 0 and position.position_side not in {"LONG", "SHORT"})
                    or (position.position_side == "LONG" and quantity < 0)
                ):
                    errors.append(f"{subject}:invalid_option_contract")
            elif position.position_side == "SHORT" or quantity < 0:
                errors.append(f"{subject}:short stock/ETF position")
            elif position.position_side != "LONG":
                errors.append(f"{subject}:position_side_unknown")
            if position.average_cost_fact.state == ProviderValueState.INVALID:
                errors.append(f"{subject}:average_cost_invalid")
            elif quantity != 0 and position.security_type not in OPTION_SECURITY_TYPES:
                if position.average_cost_fact.state != ProviderValueState.VALID:
                    errors.append(f"{subject}:average_cost_missing")
                elif position.exact_average_cost < 0:
                    errors.append(f"{subject}:average_cost_negative")
            if position.currency_explicit and not position.currency_valid:
                errors.append(f"{subject}:currency_invalid")
            if position.market:
                try:
                    _target_descriptor(position)
                except ValueError:
                    errors.append(f"{subject}:market_unsupported")
        if errors:
            raise ValueError(
                "invalid authoritative Futu position slice: "
                + "; ".join(errors)
            )

    @staticmethod
    def _public_source_metadata(snapshot: Any) -> dict[str, Any]:
        position_snapshot_included = hasattr(snapshot, "positions")
        return {
            "provider": snapshot.source,
            "source_snapshot_id": snapshot.source_snapshot_id,
            "observed_at_utc": snapshot.observed_at_utc,
            "account_fingerprint": snapshot.account_fingerprint,
            "profile_fingerprint": snapshot.profile_fingerprint,
            "trd_env": snapshot.trd_env,
            "trd_market": snapshot.trd_market,
            "cash": {
                "mode": "per_currency",
                "present": all(
                    (snapshot.cash_present_by_currency or {}).get(currency)
                    for currency in FutuOpenApiBalanceProvider.CASH_COLUMNS
                ),
                "source_fields": dict(snapshot.cash_source_fields or {}),
                "present_by_currency": dict(
                    snapshot.cash_present_by_currency or {}
                ),
            },
            "account_assets": snapshot.account_assets,
            "pending_asset": {
                "amount": getattr(snapshot, "pending_asset", None),
                "currency": getattr(snapshot, "pending_asset_currency", None),
                "scope": "account_aggregate",
            },
            "fund_mmf": {
                "present": snapshot.mmf_present,
                "source_field": snapshot.mmf_source_field,
            },
            "refresh_cache": snapshot.refresh_cache,
            "account_verified": snapshot.account_verified,
            "pagination_complete": snapshot.pagination_complete,
            "position_snapshot_included": position_snapshot_included,
            "position_count": (
                len(snapshot.positions) if position_snapshot_included else None
            ),
            "payload_sha256": FutuBalanceSyncService._snapshot_payload_sha256(snapshot),
        }

    @staticmethod
    def _snapshot_payload_sha256(snapshot: Any) -> str:
        snapshot = getattr(snapshot, 'raw_snapshot', snapshot)
        positions = [
            {
                "asset_id": str(item.asset_id),
                "security_type": str(item.security_type),
                "quantity": str(item.quantity),
                "quantity_state": item.quantity_fact.state.value,
                "average_cost": canonical_holding_number(item.exact_average_cost) if item.exact_average_cost is not None else None,
                "average_cost_state": item.average_cost_fact.state.value,
                "currency": str(item.currency),
                "currency_explicit": item.currency_explicit,
                "currency_valid": item.currency_valid,
                "market": str(item.market),
                "position_side": str(item.position_side),
                "trade_activity": {key: str(value) for key, value in sorted(item.trade_activity.items())},
            }
            for item in getattr(snapshot, "positions", ())
        ]
        positions.sort(
            key=lambda item: (
                item["market"],
                item["asset_id"],
                item["security_type"],
                item["position_side"],
            )
        )
        payload = {
            "account_fingerprint": snapshot.account_fingerprint,
            "profile_fingerprint": snapshot.profile_fingerprint,
            "trd_env": snapshot.trd_env,
            "trd_market": snapshot.trd_market,
            "cash_by_currency": {
                currency: None if value is None else str(value)
                for currency, value in sorted(
                    (snapshot.cash_by_currency or {}).items()
                )
            },
            "pending_asset": snapshot.pending_asset,
            "pending_asset_currency": snapshot.pending_asset_currency,
            "account_assets": snapshot.account_assets,
            "fund_mmf": None if snapshot.mmf is None else str(snapshot.mmf),
            "position_snapshot_included": hasattr(snapshot, "positions"),
            "positions": positions,
        }
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _resolve_position_costs(self, snapshot, *, account, broker):
        if snapshot.source != 'futu-openapi':
            return snapshot
        fresh = self.storage.get_holdings_fresh(account=account, include_empty=True)
        existing = {}
        for row in fresh:
            if row.account != account or row.broker != broker:
                continue
            if row.asset_id in existing:
                raise ValueError('duplicate existing Futu holding')
            existing[row.asset_id] = row
        positions, decisions = [], []
        for position in snapshot.positions:
            current = existing.get(position.asset_id)
            if (position.security_type in self.ELIGIBLE_SECURITY_TYPES
                    and current is not None and can_adopt_cost(
                    position, current, account=account, broker=broker,
                    descriptor=_target_descriptor(position))):
                positions.append(adopt_position(position, current))
                decisions.append(dict(
                    account=account, broker=broker, asset_id=position.asset_id,
                    observed_cost=canonical_holding_number(position.exact_average_cost),
                    adopted_cost=canonical_holding_number(current.exact_avg_cost),
                    reason='native_float_adjacent_no_observed_activity',
                    baseline_record_id=current.record_id,
                    baseline_digest=holding_state_digest(current),
                    activity={key: str(value) for key, value in position.trade_activity.items()},
                ))
            else:
                positions.append(position)
        return CostDecisionSnapshot(snapshot, tuple(positions), tuple(decisions))

    def _verify_position_costs(self, targets, *, account, broker, fresh=None):
        if fresh is None:
            fresh = self.storage.get_holdings_fresh(account=account, include_empty=True)
        actual = {row.asset_id: row for row in fresh if row.account == account and row.broker == broker}
        differences = []
        all_fields = set()
        for target in targets:
            row = actual.get(target.asset_id)
            if row is None and target.allow_missing:
                continue
            fields = set()
            if row is None or row.exact_quantity != target.quantity:
                fields.add('quantity')
            if row is None or row.exact_avg_cost != target.avg_cost:
                fields.add('avg_cost')
            if row is None or row.contract_multiplier != target.contract_multiplier:
                fields.add('contract_multiplier')
            if (row is None or row.account != target.account or row.broker != target.broker
                    or row.asset_type != target.asset_type or row.currency != target.currency
                    or (target.record_id is not None and row.record_id != target.record_id)):
                fields.add('identity')
            if fields:
                differences.append(dict(asset_id=target.asset_id, fields=sorted(fields)))
                all_fields.update(fields)
        if differences:
            raise FutuPositionProofError(all_fields, differences)

    @staticmethod
    def _record_position_proof_failure(exc, result, *, unavailable=False):
        if not isinstance(exc, FutuPositionProofError):
            if unavailable:
                reconciliation = result.setdefault('reconciliation', {})
                reconciliation['status'] = result['quality_status'] = 'unavailable'
                datasets = reconciliation.setdefault('datasets', {})
                for key in ('pm.holdings_quantity', 'pm.cost_basis'):
                    datasets[key] = dict(status='unavailable', reason_code='FINAL_POSITION_PROOF_UNAVAILABLE',
                                         diff_count=0, diff_subjects=[])
            return
        datasets = result.setdefault('reconciliation', {}).setdefault('datasets', {})
        result['reconciliation']['status'] = 'untrusted'
        for fields, dataset in (({'avg_cost', 'identity'}, 'pm.cost_basis'),
                                 ({'quantity', 'contract_multiplier', 'identity'}, 'pm.holdings_quantity')):
            if fields & exc.fields:
                subjects = sorted({item['asset_id'] for item in exc.differences if fields & set(item['fields'])})
                datasets[dataset] = dict(status='untrusted', reason_code='FINAL_EXACT_READBACK_MISMATCH',
                                         diff_count=len(subjects), diff_subjects=subjects,
                                         differences=[item for item in exc.differences if fields & set(item['fields'])])

    def _build_position_diff(
        self,
        positions: Sequence[FutuPositionSnapshot],
        *,
        account: str,
        broker: str,
        allow_empty_stock_snapshot: bool,
        option_markets: frozenset[str] = frozenset(),
        exact_targets: Optional[list[FutuPositionTarget]] = None,
    ) -> tuple[list[FutuHoldingSyncItem], list[Holding]]:
        eligible: dict[str, FutuPositionSnapshot] = {}
        for position in positions:
            if position.security_type not in self.ELIGIBLE_SECURITY_TYPES:
                continue
            if position.asset_id in eligible:
                raise ValueError(f"duplicate normalized Futu position: {position.asset_id}")
            eligible[position.asset_id] = position

        matchable_types = self.STOCK_SYNC_ASSET_TYPES | self.LEGACY_ETF_ASSET_TYPES | {AssetType.OPTION}
        existing: dict[str, Holding] = {}
        for holding in self.storage.get_holdings_fresh(
            account=account,
            include_empty=True,
        ):
            if (holding.broker or "") != broker or holding.asset_type not in matchable_types:
                continue
            if holding.asset_id in existing:
                raise ValueError(f"duplicate existing Futu holding: {holding.asset_id}")
            existing[holding.asset_id] = holding

        canonical_nonzero = [
            holding.asset_id
            for holding in existing.values()
            if holding.asset_type in self.STOCK_SYNC_ASSET_TYPES and holding.quantity != 0
        ]
        has_stock = any(position.security_type not in OPTION_SECURITY_TYPES for position in eligible.values())
        if not has_stock and canonical_nonzero and not allow_empty_stock_snapshot:
            raise ValueError(
                "empty eligible Futu stock snapshot would zero existing positions; "
                "re-run with allow_empty_stock_snapshot=True and confirm=True after manual verification"
            )

        items: list[FutuHoldingSyncItem] = []
        replacements: list[Holding] = []

        def append_item(asset_id: str, current: Optional[Holding], target: Optional[FutuPositionSnapshot]) -> None:
            if isinstance(target, AdoptedPosition) and (
                    current is None or current.record_id != target.baseline_record_id
                    or holding_state_digest(current) != target.baseline_digest):
                raise HoldingMutationConflictError('Futu adopted cost baseline changed')
            current_exact_quantity = current.exact_quantity if current is not None else Decimal("0")
            target_exact_quantity = target.exact_quantity if target is not None and target.exact_quantity is not None else Decimal("0")
            if target is not None and target.security_type in OPTION_SECURITY_TYPES and target.position_side == "SHORT":
                target_exact_quantity = -abs(target_exact_quantity)
            current_quantity = float(current_exact_quantity)
            target_quantity = float(target_exact_quantity)
            current_multiplier = current.contract_multiplier if current else None
            multiplier = target.contract_multiplier if target is not None else current_multiplier
            multiplier_changed = current_multiplier != multiplier
            current_exact_cost = current.exact_avg_cost if current is not None else None
            target_exact_cost = target.exact_average_cost if target is not None and target_exact_quantity != 0 else None
            current_cost = float(current_exact_cost) if current_exact_cost is not None else None
            target_cost = float(target_exact_cost) if target_exact_cost is not None else None
            quantity_changed = current_exact_quantity != target_exact_quantity
            cost_changed = current_exact_cost != target_exact_cost

            if current is None and target_quantity == 0:
                action = "unchanged"
            elif current is None:
                action = "create"
            elif target_quantity == 0 and (quantity_changed or cost_changed):
                action = "zero"
            elif quantity_changed or cost_changed or multiplier_changed:
                action = "update"
            else:
                action = "unchanged"

            if current is not None and not _valid_currency(current.currency):
                raise ValueError(
                    f"existing holding currency is invalid: {asset_id}"
                )
            if target is not None:
                target_type, target_currency, target_asset_class = _target_descriptor(target)
                if (
                    current is None
                    and action == "create"
                    and not target.currency_explicit
                ):
                    raise ValueError(
                        "explicit Futu currency required for new holding: "
                        f"{target.raw_code or target.asset_id}"
                    )
                if target_type == AssetType.OPTION and current is not None and (
                    current.asset_type != target_type or current.currency != target_currency
                ):
                    raise ValueError(f"existing option contract identity or currency disagrees with Futu: {asset_id}")
                asset_type = current.asset_type if current else target_type
                currency = current.currency if current else target_currency
                asset_class = current.asset_class if current else target_asset_class
                asset_name = current.asset_name if current else target.asset_name
                security_type = target.security_type
            else:
                asset_type = current.asset_type
                currency = current.currency
                asset_class = current.asset_class
                asset_name = current.asset_name
                if current.asset_type == AssetType.OPTION:
                    security_type = "OPTION"
                else:
                    security_type = "ETF" if current.asset_type == AssetType.EXCHANGE_FUND else "STOCK"

            if exact_targets is not None:
                exact_targets.append(FutuPositionTarget(
                    asset_id=asset_id, account=account, broker=broker, asset_type=asset_type,
                    currency=currency, quantity=target_exact_quantity, avg_cost=target_exact_cost,
                    contract_multiplier=multiplier, record_id=current.record_id if current else None,
                    allow_missing=current is None and target_exact_quantity == 0,
                ))
            items.append(FutuHoldingSyncItem(
                asset_id=asset_id,
                asset_name=asset_name,
                security_type=security_type,
                action=action,
                current_quantity=current_quantity,
                target_quantity=target_quantity,
                quantity_changed=quantity_changed,
                current_avg_cost=current_cost,
                target_avg_cost=target_cost,
                cost_changed=cost_changed,
                cost_source="average_cost",
                currency=currency,
            ))
            if action != "unchanged":
                replacement = Holding(
                    record_id=current.record_id if current else None,
                    asset_id=asset_id,
                    asset_name=asset_name,
                    asset_type=asset_type,
                    account=account,
                    broker=broker,
                    quantity=target_exact_quantity,
                    avg_cost=target_exact_cost,
                    contract_multiplier=multiplier,
                    currency=currency,
                    asset_class=current.asset_class if current else asset_class,
                    industry=current.industry if current else None,
                    tag=list(current.tag or []) if current else [],
                    created_at=current.created_at if current else None,
                    updated_at=current.updated_at if current else None,
                )
                # Keep the provider's float provenance for the existing quantity overwrite guard.
                # Cost remains an exact fact and never inherits the compatibility projection.
                replacement._quantity_from_float = target is not None and isinstance(target.quantity_fact.raw, float)
                replacements.append(replacement)

        matched: set[str] = set()
        for asset_id in sorted(eligible):
            current = existing.get(asset_id)
            if current is not None:
                matched.add(asset_id)
            append_item(asset_id, current, eligible[asset_id])

        for asset_id in sorted(set(existing) - matched):
            current = existing[asset_id]
            if (
                current.asset_type == AssetType.OPTION and current.quantity != 0
                and _market_from_code(asset_id) not in option_markets
            ):
                raise ValueError(f"cannot prove complete option position slice: {asset_id}")
            if current.asset_type in self.STOCK_SYNC_ASSET_TYPES:
                append_item(asset_id, current, None)
            elif current.asset_type == AssetType.OPTION and _market_from_code(asset_id) in option_markets:
                append_item(asset_id, current, None)

        return items, replacements

    def _fetch_balances(self, account: str) -> FutuBalanceSnapshot:
        provider = self.provider or FutuOpenApiBalanceProvider.from_account(account)
        return provider.fetch_balances()

    def _fetch_portfolio(self, account: str) -> FutuPortfolioSnapshot:
        provider = self.provider or FutuOpenApiBalanceProvider.from_account(account)
        fetch = getattr(provider, "fetch_portfolio", None)
        if not callable(fetch):
            raise RuntimeError("Futu portfolio provider does not implement fetch_portfolio()")
        return fetch()

    def _sync_asset(
        self,
        *,
        account: str,
        broker: str,
        asset_id: str,
        asset_name: str,
        asset_type: AssetType,
        target: Optional[float],
        dry_run: bool,
    ) -> list[FutuBalanceSyncItem]:
        if target is None:
            return []

        synced = self.cash_service.sync_cash_like_balance(
            account=account,
            asset_id=asset_id,
            asset_name=asset_name,
            asset_type=asset_type,
            target=target,
            broker=broker,
            dry_run=dry_run,
        )

        return [FutuBalanceSyncItem(
            asset_id=synced["asset_id"],
            asset_name=synced["asset_name"],
            current=synced["current"],
            target=synced["target"],
            delta=synced["delta"],
            created=synced["created"],
            updated=synced["updated"],
            fields_changed=bool(synced.get("fields_changed")),
            field_updates=dict(synced.get("field_updates") or {}),
            projected_fields=dict(synced.get("projected_fields") or {}),
        )]

    @staticmethod
    def _failure(account: str, broker: str, dry_run: bool, error: str) -> dict[str, Any]:
        return {
            "success": False,
            "status": "failed",
            "account": account,
            "broker": broker,
            "dry_run": dry_run,
            "error": error,
        }


def _target_descriptor(
    position: FutuPositionSnapshot,
) -> tuple[AssetType, str, Optional[AssetClass]]:
    market = position.market.upper()
    currency = _normalize_currency(position.currency, market)
    if position.security_type in OPTION_SECURITY_TYPES:
        asset_type = AssetType.OPTION
    elif position.security_type == "ETF":
        asset_type = AssetType.EXCHANGE_FUND
    elif market == "HK":
        asset_type = AssetType.HK_STOCK
    elif market == "US":
        asset_type = AssetType.US_STOCK
    elif market in {"SH", "SZ", "CN"}:
        asset_type = AssetType.A_STOCK
    else:
        raise ValueError(f"unsupported Futu market for stock sync: {market}")

    asset_class = asset_class_for_economic_exposure(asset_type)
    return asset_type, currency, asset_class


def _normalize_futu_code(code: str) -> str:
    value = str(code or "").strip()
    if "." not in value:
        return value
    market, symbol = value.split(".", 1)
    if market.upper() in {"HK", "US", "SH", "SZ", "CN", "SG", "JP", "AU", "CA", "MY"}:
        return symbol
    return value


def _market_from_code(code: str, fallback: Any = None) -> str:
    value = str(code or "").strip()
    if "." in value:
        return value.split(".", 1)[0].upper()
    fallback_value = str(fallback or "").strip().upper()
    return fallback_value if fallback_value and fallback_value != "N/A" else ""


def _normalize_currency(value: Any, market: str) -> str:
    currency = str(value or "").strip().upper()
    if currency == "CNH":
        return "CNY"
    if currency and currency != "N/A":
        return currency
    if market == "HK":
        return "HKD"
    if market == "US":
        return "USD"
    return "CNY"


def _valid_currency(value: Any) -> bool:
    candidate = str(value or "").strip().upper()
    try:
        Currency(candidate)
    except ValueError:
        return False
    return True


def _optional_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("NaN")


def _rows(data: Any) -> list[dict[str, Any]]:
    if hasattr(data, "to_dict"):
        return data.to_dict("records")
    if isinstance(data, list):
        return [dict(row) for row in data]
    if isinstance(data, dict):
        return [data]
    return []


def _first_row(data: Any) -> dict[str, Any]:
    rows = _rows(data)
    return rows[0] if rows else {}
