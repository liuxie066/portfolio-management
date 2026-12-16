"""SqliteStorage: primary SQLite backend implementing PortfolioStorageProtocol."""
from __future__ import annotations

from contextlib import ExitStack
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, NoReturn, Optional, Sequence

from src import config
from src.domain.cash_flow_contracts import CompletedCashFlowFacts, RawCashFlowRecord
from src.domain.holding_mutations import HoldingPatch, HoldingRepairPatch, HoldingTarget
from src.domain.holdings import RawHoldingRecord
from src.domain.snapshot_contracts import (
    BoundSnapshotWriteAuthority,
    SnapshotExactSetPlan,
    SnapshotSetConflictError,
)
from src.local_cache import LocalPriceCache
from src.models import ArchivedTransaction, CashFlow, Holding, NAVHistory, PriceCache, Transaction
from src.process_lock import account_lock_key, host_quiesce_shared, nav_history_lock_key, process_lock
from src.snapshot_models import HoldingSnapshot
from src.storage.protocol import AccountSourcesDiscovery, StorageBackendName, iter_account_values
from src.time_utils import remaining_timeout

from .connection import SqliteConnectionManager, utc_now_iso
from .migrations import apply_migrations, bump_write_seq, get_write_seq, verify_schema_readonly
from .repositories import (
    SqliteAccountsRepository,
    SqliteCashFlowRepository,
    SqliteGroupsRepository,
    SqliteHoldingsRepository,
    SqliteNavHistoryRepository,
    SqliteSnapshotsRepository,
    SqliteTransactionsRepository,
)
from .repositories.nav_history import nav_row_baseline_info, upsert_nav_in_tx
from .repositories.snapshots import apply_snapshot_actions_in_tx, list_snapshots_in_conn


class SqliteStorage:
    """Local WAL SQLite primary storage backend conforming to PortfolioStorageProtocol."""

    backend_name: StorageBackendName = "sqlite"
    supports_atomic_nav_snapshot: bool = True

    def __init__(
        self,
        db_path: Optional[Path | str] = None,
        *,
        data_dir: Optional[Path | str] = None,
        local_price_cache: Optional[LocalPriceCache] = None,
        auto_initialize: bool = False,
        allow_uninitialized: bool = False,
        busy_timeout_ms: int = 10000,
    ) -> None:
        resolved_db_path = (
            Path(db_path).expanduser() if db_path is not None else config.get_sqlite_db_path()
        )
        self.db_path = resolved_db_path
        self._conn_manager = SqliteConnectionManager(
            resolved_db_path,
            data_dir=data_dir,
            busy_timeout_ms=busy_timeout_ms,
        )
        self._local_price_cache = local_price_cache or LocalPriceCache()

        self._accounts_repo = SqliteAccountsRepository(self._conn_manager)
        self._groups_repo = SqliteGroupsRepository(self._conn_manager)
        self._holdings_repo = SqliteHoldingsRepository(self._conn_manager)
        self._cash_flow_repo = SqliteCashFlowRepository(self._conn_manager)
        self._nav_history_repo = SqliteNavHistoryRepository(self._conn_manager)
        self._snapshots_repo = SqliteSnapshotsRepository(self._conn_manager)
        self._transactions_repo = SqliteTransactionsRepository(self._conn_manager)

        if auto_initialize:
            self.initialize()
        elif not allow_uninitialized:
            if not self.db_path.exists():
                raise RuntimeError(
                    "SQLite primary database is not initialized: "
                    f"{self.db_path}; run `pm storage init --backend sqlite "
                    "--cutover-date YYYY-MM-DD --confirm`"
                )
            verify_schema_readonly(self.db_path)

    @property
    def connection_manager(self) -> SqliteConnectionManager:
        return self._conn_manager

    @property
    def accounts(self) -> SqliteAccountsRepository:
        return self._accounts_repo

    @property
    def groups(self) -> SqliteGroupsRepository:
        return self._groups_repo

    @property
    def holdings(self) -> SqliteHoldingsRepository:
        return self._holdings_repo

    @property
    def cash_flow(self) -> SqliteCashFlowRepository:
        return self._cash_flow_repo

    @property
    def nav_history(self) -> SqliteNavHistoryRepository:
        return self._nav_history_repo

    @property
    def snapshots(self) -> SqliteSnapshotsRepository:
        return self._snapshots_repo

    @property
    def transactions(self) -> SqliteTransactionsRepository:
        return self._transactions_repo

    def initialize(self) -> Dict[str, Any]:
        """Idempotently initialize or migrate the primary SQLite schema."""
        return apply_migrations(self._conn_manager)

    def verify_readonly(self) -> Dict[str, Any]:
        """Independently verify integrity, foreign keys, and migration checksums."""
        return verify_schema_readonly(self.db_path)

    def get_write_seq(self) -> int:
        with self._conn_manager.read_connection() as conn:
            return get_write_seq(conn)

    # ========== Account discovery (4 business sources, never empty accounts rows) ==========

    def list_account_sources(
        self,
        *,
        deadline: float | None = None,
    ) -> AccountSourcesDiscovery:
        sources: Dict[str, List[str]] = {}
        warnings: List[Dict[str, str]] = []
        source_tables = (
            ("holdings", "holdings"),
            ("transactions", "transactions_archive"),
            ("cash_flow", "cash_flow"),
            ("nav_history", "nav_history"),
        )
        for source_name, table_name in source_tables:
            try:
                remaining_timeout(deadline, float("inf"))
                with self._conn_manager.read_connection(deadline=deadline) as conn:
                    rows = conn.execute(f"SELECT DISTINCT account FROM {table_name}").fetchall()
                remaining_timeout(deadline, float("inf"))
                found: set[str] = set()
                for row in rows:
                    for acc in iter_account_values(row["account"]):
                        if acc:
                            found.add(acc)
                sources[source_name] = sorted(found)
            except Exception as exc:
                if deadline is not None and isinstance(exc, TimeoutError):
                    raise
                warnings.append({"source": source_name, "error": str(exc)})
        return AccountSourcesDiscovery(sources=sources, warnings=warnings)

    # ========== Holdings delegation ==========

    def get_holdings(
        self,
        account: Optional[str] = None,
        asset_type: Optional[str] = None,
        include_empty: bool = False,
        *,
        deadline: float | None = None,
    ) -> List[Holding]:
        return self._holdings_repo.get_holdings(
            account=account,
            asset_type=asset_type,
            include_empty=include_empty,
            deadline=deadline,
        )

    def get_holdings_fresh(
        self,
        *,
        account: Optional[str] = None,
        asset_type: Optional[str] = None,
        include_empty: bool = True,
    ) -> List[Holding]:
        return self._holdings_repo.get_holdings_fresh(
            account=account,
            asset_type=asset_type,
            include_empty=include_empty,
        )

    def get_raw_holdings(
        self,
        *,
        account: Optional[str] = None,
        record_id: Optional[str] = None,
        deadline: float | None = None,
        require_complete: bool = False,
    ) -> List[RawHoldingRecord]:
        return self._holdings_repo.get_raw_holdings(
            account=account,
            record_id=record_id,
            deadline=deadline,
            require_complete=require_complete,
        )

    def convert_raw_holdings(self, records: Sequence[RawHoldingRecord]) -> List[Holding]:
        return self._holdings_repo.convert_raw_holdings(records)

    def get_holding(
        self,
        asset_id: str,
        account: str,
        broker: Optional[str] = None,
    ) -> Optional[Holding]:
        return self._holdings_repo.get_holding(asset_id, account, broker=broker)

    def get_holding_fresh(self, asset_id: str, account: str, broker: str) -> Optional[Holding]:
        return self._holdings_repo.get_holding_fresh(asset_id, account, broker)

    def get_cash_holdings_fresh(self, account: Optional[str] = None) -> List[Holding]:
        return self._holdings_repo.get_cash_holdings_fresh(account=account)

    def upsert_holding(self, holding: Holding) -> Holding:
        return self._holdings_repo.upsert_holding(holding)

    def apply_holding_patch(self, patch: HoldingPatch) -> Holding:
        return self._holdings_repo.apply_holding_patch(patch)

    def replace_holding(self, target: HoldingTarget | Holding) -> Holding:
        return self._holdings_repo.replace_holding(target)

    def upsert_holdings_bulk(
        self,
        holdings: List[Holding],
        mode: str = "additive",
    ) -> Dict[str, Any]:
        return self._holdings_repo.upsert_holdings_bulk(holdings, mode=mode)

    def update_holding_quantity(
        self,
        asset_id: str,
        account: str,
        quantity_change: float,
        broker: str,
    ) -> Any:
        return self._holdings_repo.update_holding_quantity(
            asset_id,
            account,
            quantity_change,
            broker,
        )

    def patch_holding_record(
        self,
        patch: HoldingRepairPatch,
        *,
        refresh_account_cache: bool = True,
    ) -> RawHoldingRecord:
        return self._holdings_repo.patch_holding_record(
            patch,
            refresh_account_cache=refresh_account_cache,
        )

    def delete_holding_if_zero(self, asset_id: str, account: str, broker: str) -> Any:
        return self._holdings_repo.delete_holding_if_zero(asset_id, account, broker)

    def delete_holding_target_if_zero(self, target: HoldingTarget) -> bool:
        return self._holdings_repo.delete_holding_target_if_zero(target)

    def delete_holding_by_record_id(self, record_id: str) -> bool:
        return self._holdings_repo.delete_holding_by_record_id(record_id)

    # ========== Cash flow delegation ==========

    def add_cash_flow(self, facts: CompletedCashFlowFacts) -> CashFlow:
        return self._cash_flow_repo.add_cash_flow(facts)

    def get_cash_flow(self, record_id: str) -> Optional[CashFlow]:
        return self._cash_flow_repo.get_cash_flow(record_id)

    def get_raw_cash_flows(
        self,
        *,
        account: Optional[str] = None,
        record_id: Optional[str] = None,
        require_complete: bool = False,
    ) -> List[RawCashFlowRecord]:
        return self._cash_flow_repo.get_raw_cash_flows(
            account=account,
            record_id=record_id,
            require_complete=require_complete,
        )

    def get_cash_flows(
        self,
        account: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> List[CashFlow]:
        return self._cash_flow_repo.get_cash_flows(
            account=account,
            start_date=start_date,
            end_date=end_date,
        )

    def get_cash_flow_aggs(self, account: str) -> Dict[str, Any]:
        return self._cash_flow_repo.get_cash_flow_aggs(account)

    def get_total_cash_flow_cny(self, account: str) -> float:
        return self._cash_flow_repo.get_total_cash_flow_cny(account)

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
    ) -> Dict[str, Any]:
        return self._cash_flow_repo.reconcile_cash_flows(
            account=account,
            dry_run=dry_run,
            fx_rates=fx_rates,
            record_id=record_id,
            manual_exchange_rate=manual_exchange_rate,
            rate_date=rate_date,
            rate_source=rate_source,
        )

    def audit_cash_flow_duplicates(self, *, account: Optional[str] = None) -> Dict[str, Any]:
        return self._cash_flow_repo.audit_cash_flow_duplicates(account=account)

    def delete_cash_flow_by_record_id(self, record_id: str) -> bool:
        return self._cash_flow_repo.delete_cash_flow_by_record_id(record_id)

    # ========== NAV history delegation ==========

    def preview_nav_write(
        self,
        nav: NAVHistory,
        *,
        overwrite_existing: bool = False,
    ) -> Dict[str, Any]:
        return self._nav_history_repo.preview_nav_write(
            nav,
            overwrite_existing=overwrite_existing,
        )

    def write_nav_record(
        self,
        nav: NAVHistory,
        overwrite_existing: bool = False,
        dry_run: bool = False,
    ) -> Any:
        return self._nav_history_repo.write_nav_record(
            nav,
            overwrite_existing=overwrite_existing,
            dry_run=dry_run,
        )

    def write_nav_records(
        self,
        nav_list: List[NAVHistory],
        mode: str = "replace",
        allow_partial: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        return self._nav_history_repo.write_nav_records(
            nav_list,
            mode=mode,
            allow_partial=allow_partial,
            dry_run=dry_run,
        )

    def get_nav_history(
        self,
        account: str,
        days: int = 365,
        *,
        fresh: bool = False,
    ) -> List[NAVHistory]:
        return self._nav_history_repo.get_nav_history(account, days=days, fresh=fresh)

    def get_latest_nav(self, account: str) -> Optional[NAVHistory]:
        return self._nav_history_repo.get_latest_nav(account)

    def get_nav_on_date(self, account: str, nav_date: Any) -> Optional[NAVHistory]:
        return self._nav_history_repo.get_nav_on_date(account, nav_date)

    def get_latest_nav_before(self, account: str, before_date: Any) -> Optional[NAVHistory]:
        return self._nav_history_repo.get_latest_nav_before(account, before_date)

    def get_total_shares(self, account: str) -> float:
        return self._nav_history_repo.get_total_shares(account)

    def audit_nav_history_duplicates(self, account: Optional[str] = None) -> Dict[str, Any]:
        return self._nav_history_repo.audit_nav_history_duplicates(account=account)

    def read_nav_maintenance_rows(self, account: str) -> List[Dict[str, Any]]:
        return self._nav_history_repo.read_nav_maintenance_rows(account)

    def patch_nav_maintenance_fields(
        self,
        record_id: str,
        field_states: Mapping[str, Any],
        dry_run: bool = False,
    ) -> Any:
        return self._nav_history_repo.patch_nav_maintenance_fields(
            record_id,
            field_states,
            dry_run=dry_run,
        )

    def patch_nav_cash_restatement(
        self,
        *,
        account: str,
        record_id: str,
        expected: Mapping[str, Any],
        target: Mapping[str, Any],
    ) -> Any:
        return self._nav_history_repo.patch_nav_cash_restatement(
            account=account,
            record_id=record_id,
            expected=expected,
            target=target,
        )

    def patch_nav_derived_fields(
        self,
        record_id: str,
        fields: Dict[str, Any],
        dry_run: bool = False,
    ) -> Any:
        return self._nav_history_repo.patch_nav_derived_fields(
            record_id,
            fields,
            dry_run=dry_run,
        )

    def patch_nav_details(
        self,
        record_id: str,
        details: Dict[str, Any],
        dry_run: bool = False,
    ) -> Any:
        return self._nav_history_repo.patch_nav_details(record_id, details, dry_run=dry_run)

    def delete_nav_by_record_id(self, record_id: str) -> bool:
        return self._nav_history_repo.delete_nav_by_record_id(record_id)

    # ========== Snapshots delegation & atomic NAV + Snapshot ==========

    def list_holding_snapshots_fresh(
        self,
        *,
        account: str,
        as_of: str,
    ) -> List[HoldingSnapshot]:
        return self._snapshots_repo.list_holding_snapshots_fresh(account=account, as_of=as_of)

    def list_holding_snapshots_raw_since(
        self,
        *,
        account: str,
        start_as_of: str,
    ) -> List[Dict[str, Any]]:
        return self._snapshots_repo.list_holding_snapshots_raw_since(
            account=account,
            start_as_of=start_as_of,
        )

    def apply_holding_snapshot_actions(
        self,
        *,
        actions: Any,
        current: Iterable[HoldingSnapshot],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        return self._snapshots_repo.apply_holding_snapshot_actions(
            actions=actions,
            current=current,
            dry_run=dry_run,
        )

    def batch_upsert_holding_snapshots(
        self,
        snapshots: List[HoldingSnapshot],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        return self._snapshots_repo.batch_upsert_holding_snapshots(snapshots, dry_run=dry_run)

    def persist_nav_and_snapshot_atomic(
        self,
        *,
        nav_record: NAVHistory,
        complete_details: Mapping[str, Any],
        plan: SnapshotExactSetPlan,
        authority: BoundSnapshotWriteAuthority,
        expected_nav_baseline: Mapping[str, Any],
        overwrite_existing: Optional[bool] = None,
        acquire_locks: bool = True,
        after_snapshot_hook: Optional[Callable[[Any], None]] = None,
    ) -> Dict[str, Any]:
        """Atomically persist exact-set holdings_snapshot + nav_history in one SQLite tx."""
        if not isinstance(expected_nav_baseline, Mapping):
            raise ValueError(
                "atomic NAV persistence requires expected_nav_baseline mapping from preview_nav_write"
            )
        expected_baseline_keys = {"exists", "record_id", "content_digest"}
        actual_baseline_keys = set(expected_nav_baseline.keys())
        if actual_baseline_keys != expected_baseline_keys:
            raise ValueError(
                "atomic NAV expected_nav_baseline has invalid keys: "
                f"expected={sorted(expected_baseline_keys)}, "
                f"actual={sorted(str(k) for k in actual_baseline_keys)}"
            )
        baseline_exists = expected_nav_baseline["exists"]
        if not isinstance(baseline_exists, bool):
            raise ValueError(
                f"atomic NAV expected_nav_baseline.exists must be bool, got {baseline_exists!r}"
            )
        baseline_record_id = expected_nav_baseline["record_id"]
        baseline_digest = expected_nav_baseline["content_digest"]
        if not baseline_exists:
            if baseline_record_id is not None or baseline_digest is not None:
                raise ValueError(
                    "atomic NAV absent baseline must have record_id=None and content_digest=None"
                )
            expected_norm = {
                "exists": False,
                "record_id": None,
                "content_digest": None,
            }
        else:
            if not isinstance(baseline_record_id, str) or not baseline_record_id.strip():
                raise ValueError(
                    "atomic NAV existing baseline requires non-empty string record_id"
                )
            if (
                not isinstance(baseline_digest, str)
                or len(baseline_digest) != 64
                or not all(ch in "0123456789abcdef" for ch in baseline_digest)
            ):
                raise ValueError(
                    "atomic NAV existing baseline requires 64-char lowercase hex content_digest"
                )
            expected_norm = {
                "exists": True,
                "record_id": baseline_record_id,
                "content_digest": baseline_digest,
            }
        authority.assert_matches(plan)
        if not authority.confirmed:
            raise PermissionError("atomic NAV + snapshot persistence requires confirmed authority")
        if plan.account != nav_record.account or plan.as_of != nav_record.date.isoformat():
            raise ValueError(
                "atomic NAV + snapshot scope mismatch: "
                f"nav=({nav_record.account}, {nav_record.date}), plan=({plan.account}, {plan.as_of})"
            )
        if overwrite_existing is not None and bool(overwrite_existing) != authority.overwrite_existing:
            raise PermissionError(
                "atomic NAV overwrite_existing conflicts with bound authority: "
                f"requested={bool(overwrite_existing)}, authority={authority.overwrite_existing}"
            )
        effective_overwrite = authority.overwrite_existing
        if expected_norm["exists"] and not effective_overwrite:
            raise ValueError(
                f"nav_history 已存在同日记录，拒绝覆盖: "
                f"account={nav_record.account}, date={nav_record.date}"
            )

        # Strictly validate complete_details & snapshot_evidence against plan + authority.
        if not isinstance(complete_details, Mapping) or not complete_details:
            raise ValueError("atomic NAV persistence requires non-empty complete_details")
        if (
            complete_details.get("snapshot_status") != "complete"
            or complete_details.get("snapshot_persisted") is not True
            or complete_details.get("snapshot_plan_digest") != plan.plan_digest
            or complete_details.get("snapshot_digest") != plan.row_digest
        ):
            raise ValueError("atomic NAV complete_details do not prove snapshot completion")
        evidence = complete_details.get("snapshot_evidence")
        if not isinstance(evidence, Mapping):
            raise ValueError("atomic NAV complete_details require snapshot_evidence")
        expected_evidence_checks = {
            "status": "complete",
            "plan_digest": plan.plan_digest,
            "target_digest": plan.target_digest,
            "row_digest": plan.row_digest,
            "authority_digest": authority.authority_digest,
            "bound_authority_digest": authority.digest,
            "run_id": authority.run_id,
            "issuer": authority.issuer,
            "overwrite_existing": authority.overwrite_existing,
        }
        evidence_mismatches = [
            key
            for key, expected_val in expected_evidence_checks.items()
            if evidence.get(key) != expected_val
        ]
        if evidence_mismatches:
            raise PermissionError(
                "atomic NAV snapshot_evidence disagrees with bound plan/authority: "
                + ", ".join(evidence_mismatches)
            )
        nav_base_details = dict(nav_record.details or {})
        if "finality" in nav_base_details and complete_details.get("finality") != nav_base_details["finality"]:
            raise ValueError("atomic NAV complete_details must preserve nav_record finality")
        finality = complete_details.get("finality")
        if isinstance(finality, Mapping):
            if finality.get("writer") and str(finality.get("writer")) != authority.issuer:
                raise PermissionError("atomic NAV finality.writer disagrees with authority.issuer")
            if finality.get("run_id") and str(finality.get("run_id")) != authority.run_id:
                raise PermissionError("atomic NAV finality.run_id disagrees with authority.run_id")
        if "run_id" in complete_details and str(complete_details.get("run_id") or "") != authority.run_id:
            raise PermissionError("atomic NAV complete_details.run_id disagrees with authority.run_id")

        with ExitStack() as stack:
            stack.enter_context(host_quiesce_shared(data_dir=self._conn_manager.quiesce_data_dir))
            if acquire_locks:
                stack.enter_context(
                    process_lock(
                        nav_history_lock_key(),
                        data_dir=self._conn_manager.quiesce_data_dir,
                    )
                )
                stack.enter_context(
                    process_lock(
                        account_lock_key(nav_record.account),
                        data_dir=self._conn_manager.quiesce_data_dir,
                    )
                )

            with self._conn_manager.write_transaction() as conn:
                now_utc = utc_now_iso()
                # 1. Verify exact nav_history baseline inside the same BEGIN IMMEDIATE tx.
                live_nav_baseline = nav_row_baseline_info(
                    conn,
                    nav_record.account,
                    nav_record.date.isoformat(),
                )
                if live_nav_baseline != expected_norm:
                    raise SnapshotSetConflictError(
                        "nav_history baseline changed before atomic commit: "
                        f"expected={expected_norm}, live={live_nav_baseline}"
                    )
                if live_nav_baseline["exists"] and not effective_overwrite:
                    raise ValueError(
                        f"nav_history 已存在同日记录，拒绝覆盖: "
                        f"account={nav_record.account}, date={nav_record.date}"
                    )

                # 2. Verify exact holdings_snapshot before-set inside the same BEGIN IMMEDIATE tx.
                current_snapshots = list_snapshots_in_conn(
                    conn,
                    account=plan.account,
                    as_of=plan.as_of,
                )
                actions = plan.exact_before_actions(current_snapshots)

                # 3. Apply holdings_snapshot exact-set diff.
                snapshot_result = apply_snapshot_actions_in_tx(
                    conn,
                    actions=actions,
                    current=current_snapshots,
                    now_utc=now_utc,
                )

                if callable(after_snapshot_hook):
                    after_snapshot_hook(conn)

                # 4. Upsert nav_history with complete snapshot details & finality.
                nav_to_write = nav_record.model_copy(deep=True)
                nav_to_write.details = dict(complete_details)
                nav_record_id, was_existing = upsert_nav_in_tx(
                    conn,
                    nav_to_write,
                    overwrite_existing=effective_overwrite,
                    preserve_none=True,
                    now_utc=now_utc,
                )

                # 5. Read back exact snapshot set inside tx to prove invariant before commit.
                readback_snapshots = list_snapshots_in_conn(
                    conn,
                    account=plan.account,
                    as_of=plan.as_of,
                )
                residual_after = plan.residual_actions(readback_snapshots)
                if residual_after.mutation_count:
                    raise RuntimeError(
                        "atomic holdings_snapshot readback mismatch: "
                        f"{residual_after.summary()}"
                    )

                # 6. Bump monotonic write_seq inside the same transaction.
                write_seq = bump_write_seq(conn)

            nav_record.record_id = nav_record_id
            nav_record.details = dict(complete_details)
            return {
                "nav_record_id": nav_record_id,
                "existing_nav": was_existing,
                "snapshot_result": {
                    **snapshot_result,
                    "verified": True,
                    "plan_digest": plan.plan_digest,
                    "target_digest": plan.target_digest,
                    "row_digest": plan.row_digest,
                    "row_count": len(readback_snapshots),
                },
                "write_seq": write_seq,
            }

    # ========== Transactions archive delegation ==========

    def get_transaction(self, record_id: str) -> Optional[ArchivedTransaction]:
        return self._transactions_repo.get_transaction(record_id)

    def get_transactions(
        self,
        account: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        tx_type: Optional[str] = None,
    ) -> List[ArchivedTransaction]:
        return self._transactions_repo.get_transactions(
            account=account,
            start_date=start_date,
            end_date=end_date,
            tx_type=tx_type,
        )

    def find_archived_transaction_by_request_id(
        self,
        *,
        account: str,
        request_id: str,
    ) -> Optional[ArchivedTransaction]:
        return self._transactions_repo.find_archived_transaction_by_request_id(
            account=account,
            request_id=request_id,
        )

    def add_transaction(self, tx: Transaction) -> NoReturn:
        self._transactions_repo.add_transaction(tx)

    def delete_transaction_by_record_id(self, record_id: str) -> NoReturn:
        self._transactions_repo.delete_transaction_by_record_id(record_id)

    # ========== Compensation mirror & local price cache ==========

    def mirror_compensation_task(
        self,
        task: Mapping[str, Any],
        *,
        mirror_record_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not isinstance(task, Mapping):
            raise TypeError("compensation mirror task must be an object")
        task_id = str(task.get("task_id") or "").strip()
        if not task_id:
            raise ValueError("compensation mirror requires task_id")
        return {
            "status": "skipped_unconfigured",
            "task_id": task_id,
            "error": "sqlite backend does not mirror compensation tasks to Feishu",
        }

    def get_price(
        self,
        asset_id: str,
        *,
        allow_expired: bool = False,
        max_stale_after_expiry_sec: int = 0,
    ) -> Optional[PriceCache]:
        if not allow_expired and max_stale_after_expiry_sec == 0:
            return self._local_price_cache.get(asset_id)
        return self._local_price_cache.get(
            asset_id,
            allow_expired=allow_expired,
            max_stale_after_expiry_sec=max_stale_after_expiry_sec,
        )

    def save_price(self, price: PriceCache) -> Any:
        self._local_price_cache.save(price)

    def get_all_prices(self) -> List[PriceCache]:
        return self._local_price_cache.get_all()
