"""Unified storage protocol and backend-neutral error/discovery contracts."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    NoReturn,
    Optional,
    Protocol,
    Sequence,
    runtime_checkable,
)

from src.domain.cash_flow_contracts import CompletedCashFlowFacts, RawCashFlowRecord
from src.domain.holding_mutations import HoldingPatch, HoldingRepairPatch, HoldingTarget
from src.domain.holdings import RawHoldingRecord
from src.models import ArchivedTransaction, CashFlow, Holding, NAVHistory, PriceCache, Transaction
from src.snapshot_models import HoldingSnapshot

StorageBackendName = Literal["feishu", "sqlite"]


def iter_account_values(value: Any) -> Iterable[str]:
    """Extract normalized non-empty account identifiers from scalar/nested storage values."""
    if value is None:
        return
    if isinstance(value, str):
        account = value.strip()
        if account:
            yield account
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            yield from iter_account_values(item)
        return
    if isinstance(value, dict):
        for key in ("text", "name", "value"):
            if key in value:
                yield from iter_account_values(value.get(key))
        return

    account = str(value).strip()
    if account:
        yield account


class StorageError(RuntimeError):
    """Base error raised by storage factory or backend implementations."""


class UnsupportedStorageOperationError(StorageError):
    """Raised when the configured storage backend does not support an operation."""

    def __init__(self, message: str, *, code: str = "UNSUPPORTED_STORAGE_OPERATION") -> None:
        self.code = code
        super().__init__(message)


class FeishuBackendRequiredError(UnsupportedStorageOperationError):
    """Raised when a Feishu Bitable-only entrypoint runs under a non-Feishu backend."""

    def __init__(self, feature: str) -> None:
        self.feature = feature
        super().__init__(
            f"FEISHU_BACKEND_REQUIRED: {feature} is only supported when storage.backend='feishu'",
            code="FEISHU_BACKEND_REQUIRED",
        )


class StorageBackendNotImplementedError(StorageError):
    """Raised when a recognized storage backend is not implemented in this build."""

    def __init__(self, backend: str) -> None:
        self.backend = backend
        self.code = "STORAGE_BACKEND_NOT_IMPLEMENTED"
        super().__init__(
            f"STORAGE_BACKEND_NOT_IMPLEMENTED: storage.backend={backend!r} is not implemented yet"
        )


@dataclass(frozen=True)
class AccountSourcesDiscovery:
    """Per-source account discovery preserving empty-source vs error distinction."""

    sources: Dict[str, List[str]]
    warnings: List[Dict[str, str]]


def validate_account_sources_discovery(
    discovery: Any,
) -> tuple[Dict[str, List[str]], List[Dict[str, str]]]:
    """Validate an account-discovery payload returned by storage.list_account_sources."""
    if discovery is None:
        raise ValueError("storage.list_account_sources returned invalid discovery payload: None")
    raw_sources = getattr(discovery, "sources", None)
    raw_warnings = getattr(discovery, "warnings", None)
    if not isinstance(raw_sources, Mapping) or not isinstance(raw_warnings, list):
        raise ValueError(
            "storage.list_account_sources returned invalid discovery payload: "
            "expected sources mapping and warnings list"
        )

    validated_warnings: List[Dict[str, str]] = []
    for warning in raw_warnings:
        if not isinstance(warning, Mapping):
            raise ValueError(
                "storage.list_account_sources returned invalid discovery payload: "
                f"warning entry must be a mapping, got {type(warning).__name__}"
            )
        validated_warnings.append(dict(warning))

    validated_sources: Dict[str, List[str]] = {}
    for source_name, source_accounts in raw_sources.items():
        if not isinstance(source_name, str) or not source_name.strip():
            raise ValueError(
                "storage.list_account_sources returned invalid discovery payload: "
                f"source key must be a non-empty string, got {source_name!r}"
            )
        if not isinstance(source_accounts, (list, tuple, set)):
            raise ValueError(
                "storage.list_account_sources returned invalid discovery payload: "
                f"source {source_name!r} accounts must be a list/tuple/set of strings, "
                f"got {type(source_accounts).__name__}"
            )
        cleaned: List[str] = []
        for account in source_accounts:
            if not isinstance(account, str):
                raise ValueError(
                    "storage.list_account_sources returned invalid discovery payload: "
                    f"source {source_name!r} contains non-string account: {type(account).__name__}"
                )
            normalized = account.strip()
            if normalized:
                cleaned.append(normalized)
        validated_sources[source_name] = cleaned

    return validated_sources, validated_warnings


@runtime_checkable
class InitializableStorageProtocol(Protocol):
    """Optional protocol for storage backends that support explicit schema initialization."""

    def initialize(self) -> Any: ...


@runtime_checkable
class CacheWarmingStorageProtocol(Protocol):
    """Optional cache-warming helpers implemented by remote-backed adapters."""

    def preload_holdings_index(
        self,
        account: Optional[str] = None,
        *,
        deadline: float | None = None,
    ) -> Dict[str, Any]: ...

    def preload_cash_flow_aggs(
        self,
        account: str,
        force_refresh: bool = False,
    ) -> Dict[str, Any]: ...

    def preload_nav_index(
        self,
        account: str,
        force_refresh: bool = False,
    ) -> Dict[str, Any]: ...

    def get_nav_index(self, account: str) -> Dict[str, Any]: ...


@runtime_checkable
class PortfolioStorageProtocol(Protocol):
    """Unified storage contract shared by FeishuStorage and future SqliteStorage."""

    backend_name: StorageBackendName
    supports_atomic_nav_snapshot: bool

    @property
    def holdings(self) -> Any: ...

    @property
    def cash_flow(self) -> Any: ...

    @property
    def nav_history(self) -> Any: ...

    @property
    def snapshots(self) -> Any: ...

    @property
    def transactions(self) -> Any: ...

    @property
    def accounts(self) -> Any:
        """Account registry repository (FeishuStorage raises UnsupportedStorageOperationError)."""
        ...

    @property
    def groups(self) -> Any:
        """Account-group repository (FeishuStorage raises UnsupportedStorageOperationError)."""
        ...

    def list_account_sources(
        self,
        *,
        deadline: float | None = None,
    ) -> AccountSourcesDiscovery: ...

    # ---- holdings ----
    def get_holdings(
        self,
        account: Optional[str] = None,
        asset_type: Optional[str] = None,
        include_empty: bool = False,
        *,
        deadline: float | None = None,
    ) -> List[Holding]: ...

    def get_holdings_fresh(
        self,
        *,
        account: Optional[str] = None,
        asset_type: Optional[str] = None,
        include_empty: bool = True,
    ) -> List[Holding]: ...

    def get_raw_holdings(
        self,
        *,
        account: Optional[str] = None,
        record_id: Optional[str] = None,
        deadline: float | None = None,
        require_complete: bool = False,
    ) -> List[RawHoldingRecord]: ...

    def convert_raw_holdings(
        self,
        records: Sequence[RawHoldingRecord],
    ) -> List[Holding]: ...

    def get_holding(
        self,
        asset_id: str,
        account: str,
        broker: Optional[str] = None,
    ) -> Optional[Holding]: ...

    def get_holding_fresh(
        self,
        asset_id: str,
        account: str,
        broker: str,
    ) -> Optional[Holding]: ...

    def get_cash_holdings_fresh(
        self,
        account: Optional[str] = None,
    ) -> List[Holding]: ...

    def upsert_holding(self, holding: Holding) -> Holding: ...

    def apply_holding_patch(self, patch: HoldingPatch) -> Holding: ...

    def replace_holding(self, target: HoldingTarget | Holding) -> Holding: ...

    def upsert_holdings_bulk(
        self,
        holdings: List[Holding],
        mode: str = "additive",
    ) -> Dict[str, Any]: ...

    def update_holding_quantity(
        self,
        asset_id: str,
        account: str,
        quantity_change: float,
        broker: str,
    ) -> Any: ...

    def patch_holding_record(
        self,
        patch: HoldingRepairPatch,
        *,
        refresh_account_cache: bool = True,
    ) -> RawHoldingRecord: ...

    def delete_holding_if_zero(
        self,
        asset_id: str,
        account: str,
        broker: str,
    ) -> Any: ...

    def delete_holding_target_if_zero(self, target: HoldingTarget) -> bool: ...

    def delete_holding_by_record_id(self, record_id: str) -> bool: ...

    # ---- cash_flow ----
    def add_cash_flow(self, facts: CompletedCashFlowFacts) -> CashFlow: ...

    def get_cash_flow(self, record_id: str) -> Optional[CashFlow]: ...

    def get_raw_cash_flows(
        self,
        *,
        account: Optional[str] = None,
        record_id: Optional[str] = None,
        require_complete: bool = False,
    ) -> List[RawCashFlowRecord]: ...

    def get_cash_flows(
        self,
        account: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> List[CashFlow]: ...

    def get_cash_flow_aggs(self, account: str) -> Dict[str, Any]: ...

    def get_total_cash_flow_cny(self, account: str) -> float: ...

    def reconcile_cash_flows(
        self,
        account: Optional[str] = None,
        *,
        dry_run: bool = True,
        fx_rates: Optional[Dict[str, Any]] = None,
        record_id: Optional[str] = None,
        manual_exchange_rate: Optional[float] = None,
        rate_date: Optional[date] = None,
        rate_source: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def audit_cash_flow_duplicates(
        self,
        *,
        account: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def delete_cash_flow_by_record_id(self, record_id: str) -> bool: ...

    # ---- nav_history ----
    def write_nav_record(
        self,
        nav: NAVHistory,
        overwrite_existing: bool = False,
        dry_run: bool = False,
    ) -> Any: ...

    def write_nav_records(
        self,
        nav_list: List[NAVHistory],
        mode: str = "replace",
        allow_partial: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]: ...

    def get_nav_history(
        self,
        account: str,
        days: int = 365,
        *,
        fresh: bool = False,
    ) -> List[NAVHistory]: ...

    def get_latest_nav(self, account: str) -> Optional[NAVHistory]: ...

    def get_nav_on_date(self, account: str, nav_date: Any) -> Optional[NAVHistory]: ...

    def get_latest_nav_before(self, account: str, before_date: Any) -> Optional[NAVHistory]: ...

    def get_total_shares(self, account: str) -> float: ...

    def audit_nav_history_duplicates(self, account: Optional[str] = None) -> Dict[str, Any]: ...

    def read_nav_maintenance_rows(self, account: str) -> List[Dict[str, Any]]: ...

    def patch_nav_maintenance_fields(
        self,
        record_id: str,
        field_states: Mapping[str, Any],
        dry_run: bool = False,
    ) -> Any: ...

    def patch_nav_cash_restatement(
        self,
        *,
        account: str,
        record_id: str,
        expected: Mapping[str, Any],
        target: Mapping[str, Any],
    ) -> Any: ...

    def patch_nav_derived_fields(
        self,
        record_id: str,
        fields: Dict[str, Any],
        dry_run: bool = False,
    ) -> Any: ...

    def patch_nav_details(
        self,
        record_id: str,
        details: Dict[str, Any],
        dry_run: bool = False,
    ) -> Any: ...

    def delete_nav_by_record_id(self, record_id: str) -> bool: ...

    # ---- holdings_snapshot ----
    def list_holding_snapshots_fresh(
        self,
        *,
        account: str,
        as_of: str,
    ) -> List[HoldingSnapshot]: ...

    def list_holding_snapshots_raw_since(
        self,
        *,
        account: str,
        start_as_of: str,
    ) -> List[Dict[str, Any]]: ...

    def apply_holding_snapshot_actions(
        self,
        *,
        actions: Any,
        current: Iterable[HoldingSnapshot],
        dry_run: bool = False,
    ) -> Dict[str, Any]: ...

    def batch_upsert_holding_snapshots(
        self,
        snapshots: List[HoldingSnapshot],
        dry_run: bool = False,
    ) -> Dict[str, Any]: ...

    # ---- transactions archive & read-only tombstones ----
    def get_transaction(self, record_id: str) -> Optional[ArchivedTransaction]: ...

    def get_transactions(
        self,
        account: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        tx_type: Optional[str] = None,
    ) -> List[ArchivedTransaction]: ...

    def find_archived_transaction_by_request_id(
        self,
        *,
        account: str,
        request_id: str,
    ) -> Optional[ArchivedTransaction]: ...

    def add_transaction(self, tx: Transaction) -> NoReturn: ...

    def delete_transaction_by_record_id(self, record_id: str) -> NoReturn: ...

    # ---- compensation mirror ----
    def mirror_compensation_task(
        self,
        task: Mapping[str, Any],
        *,
        mirror_record_id: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    # ---- price cache ----
    def get_price(
        self,
        asset_id: str,
        *,
        allow_expired: bool = False,
        max_stale_after_expiry_sec: int = 0,
    ) -> Optional[PriceCache]: ...

    def save_price(self, price: PriceCache) -> Any: ...

    def get_all_prices(self) -> List[PriceCache]: ...
