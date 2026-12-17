"""Multi-account sync gaps, dual-track freshness, and valuation status service.

Implements v7 §4 & §5.3 (`GET /api/lynx/v1/status/sync-and-gaps`):
- Strictly read-only (zero writes across all three SQLite databases and files).
- Evaluates each account independently: latest NAV date & finality vs expected
  business day, online Futu sync freshness, manual snapshot freshness,
  unresolved/applying/compensation cash-flow effects, and foreign FX confirmation gaps.
- Summarizes group-level freshness & gap alignment without EVER summing or
  averaging member NAVs or returns (`composite_nav_supported: False`).
"""
from __future__ import annotations

from datetime import UTC, date, datetime
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from src import config
from src.app.account_group_service import derive_account_sync_mode
from src.app.business_calendar_service import BusinessCalendarService
from src.app.cash_flow_effect_store import CashFlowEffectStore, UNRESOLVED_STATES
from src.app.cash_flow_fx_confirmation import evaluate_cash_flow_fx_confirmation
from src.app.compensation_service import CompensationService
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.nav_finality import evaluate_nav_finality
from src.app.operation_state_store import OperationStateStore
from src.domain.cash_flow_contracts import (
    CompletedCashFlowFacts,
    cash_flow_generated_fingerprint,
)
from src.storage.sqlite.connection import parse_strict_decimal


DEFAULT_FUTU_SYNC_STALE_HOURS = 36.0
DEFAULT_MANUAL_SNAPSHOT_STALE_DAYS = 14


def _parse_utc(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _find_latest_recovery_manifest(backup_root: Optional[Path]) -> dict[str, Any]:
    if backup_root is None or not backup_root.exists():
        return {
            "status": "none",
            "backup_dir": None,
            "created_at_utc": None,
            "write_seq": None,
        }
    manifests: list[tuple[str, Path, dict[str, Any]]] = []
    candidates = []
    if (backup_root / "manifest.json").is_file():
        candidates.append(backup_root / "manifest.json")
    for child in sorted(backup_root.iterdir()):
        if child.is_dir() and (child / "manifest.json").is_file():
            candidates.append(child / "manifest.json")
    for manifest_path in candidates:
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("mode") != "consistent-recovery":
            continue
        created = str(data.get("created_at_utc") or "")
        manifests.append((created, manifest_path.parent, data))
    if not manifests:
        return {
            "status": "none",
            "backup_dir": None,
            "created_at_utc": None,
            "write_seq": None,
        }
    manifests.sort(key=lambda item: (item[0], str(item[1])))
    created, folder, latest = manifests[-1]
    return {
        "status": "available",
        "backup_dir": str(folder),
        "created_at_utc": created or None,
        "write_seq": latest.get("write_seq"),
        "quiesce_mode": latest.get("quiesce_mode"),
    }


class SyncStatusService:
    """Read-only calculator for multi-account sync freshness, blockers, and gaps."""

    def __init__(
        self,
        *,
        storage: Any,
        effect_store: Optional[CashFlowEffectStore] = None,
        operation_store: Optional[OperationStateStore] = None,
        evidence_store: Optional[FutuSyncEvidenceStore] = None,
        compensation: Optional[CompensationService] = None,
        calendar: Optional[BusinessCalendarService] = None,
        backup_root: Optional[Path | str] = None,
        now_utc_factory: Optional[Callable[[], datetime]] = None,
        futu_profiles: Optional[Mapping[str, Any]] = None,
        futu_sync_stale_hours: float = DEFAULT_FUTU_SYNC_STALE_HOURS,
        manual_snapshot_stale_days: int = DEFAULT_MANUAL_SNAPSHOT_STALE_DAYS,
    ) -> None:
        self.storage = storage
        self.effect_store = effect_store
        self.operation_store = operation_store
        self.evidence_store = evidence_store or FutuSyncEvidenceStore()
        self.compensation = compensation
        self.calendar = calendar or BusinessCalendarService.from_config()
        self.backup_root = (
            Path(backup_root).expanduser()
            if backup_root is not None
            else (config.get_data_dir() / "backups")
        )
        self.now_utc_factory = now_utc_factory or (lambda: datetime.now(UTC))
        self._explicit_futu_profiles = (
            dict(futu_profiles) if futu_profiles is not None else None
        )
        self.futu_sync_stale_hours = float(futu_sync_stale_hours)
        self.manual_snapshot_stale_days = int(manual_snapshot_stale_days)

    def _futu_profiles(self) -> dict[str, Any]:
        if self._explicit_futu_profiles is not None:
            return dict(self._explicit_futu_profiles)
        return dict(config.get("futu.profiles", {}) or {})

    def _schema_and_write_seq(self) -> tuple[Optional[int], Optional[int]]:
        if getattr(self.storage, "backend_name", None) != "sqlite":
            return None, None
        conn_mgr = getattr(self.storage, "connection_manager", None)
        if conn_mgr is None:
            return None, None
        with conn_mgr.read_connection() as conn:
            ver_row = conn.execute(
                "SELECT MAX(version) AS v FROM schema_migrations"
            ).fetchone()
            seq_row = conn.execute(
                "SELECT value FROM db_meta WHERE key = 'write_seq'"
            ).fetchone()
        schema_version = int(ver_row["v"]) if ver_row and ver_row["v"] is not None else None
        write_seq = int(seq_row["value"]) if seq_row and seq_row["value"] is not None else None
        return schema_version, write_seq

    def _load_accounts_metadata(self) -> list[dict[str, Any]]:
        if getattr(self.storage, "backend_name", None) == "sqlite" and hasattr(self.storage, "accounts"):
            return list(self.storage.accounts.list_accounts(include_archived=True))
        discovery = self.storage.list_account_sources()
        all_ids = sorted({acc for accs in discovery.sources.values() for acc in accs})
        return [
            {
                "account_id": acc_id,
                "display_name": acc_id,
                "account_kind": "standard",
                "base_currency": "CNY",
                "sync_mode": "manual",
                "nav_enabled": True,
                "start_year": None,
                "online_sync_at_utc": None,
                "manual_snapshot_at_utc": None,
                "status": "active",
            }
            for acc_id in all_ids
        ]

    def _live_flow_accounts(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        try:
            for raw in self.storage.get_raw_cash_flows():
                rid = str(getattr(raw, "record_id", "") or "").strip()
                fields = raw.canonical_fields() if hasattr(raw, "canonical_fields") else {}
                acc = str(fields.get("account") or "").strip()
                if rid and acc:
                    mapping[rid] = acc
        except Exception:
            pass
        return mapping

    def _affected_accounts_for_effect(
        self,
        eff: dict[str, Any],
        store: CashFlowEffectStore,
        live_flow_accounts: Optional[dict[str, str]] = None,
    ) -> set[str]:
        accounts: set[str] = {
            str(eff.get("account") or "").strip(),
            str((eff.get("source") or {}).get("account") or "").strip(),
        }
        if eff.get("effect_kind") == "cash_flow":
            previous = store.get_previous_applied(str(eff.get("effect_id") or ""))
            if previous:
                accounts.add(str(previous.get("account") or "").strip())
                accounts.add(str((previous.get("source") or {}).get("account") or "").strip())
            if eff.get("state") == "compensation_pending" and live_flow_accounts is not None:
                accounts.add(live_flow_accounts.get(str(eff.get("record_id") or ""), ""))
        raw_before = eff.get("before")
        before_items = (
            raw_before
            if isinstance(raw_before, list)
            else ([raw_before] if isinstance(raw_before, dict) else [])
        )
        for item in before_items:
            if isinstance(item, dict):
                accounts.add(str(item.get("account") or "").strip())
        for target in eff.get("targets") or ():
            if isinstance(target, dict):
                accounts.add(str(target.get("account") or "").strip())
        return {acc for acc in accounts if acc}

    def _load_effects_by_account(self) -> dict[str, list[dict[str, Any]]]:
        store = self.effect_store
        if store is None:
            db_path = CashFlowEffectStore.resolve_db_path()
            if not db_path.exists():
                return {}
            store = CashFlowEffectStore(db_path=db_path, read_only=True)
        unresolved = store.list_effects(latest_only=True, states=UNRESOLVED_STATES)
        live_flow_accounts: Optional[dict[str, str]] = None
        if any(
            eff.get("effect_kind") == "cash_flow" and eff.get("state") == "compensation_pending"
            for eff in unresolved
        ):
            live_flow_accounts = self._live_flow_accounts()
        by_acc: dict[str, list[dict[str, Any]]] = {}
        seen_per_acc: dict[str, set[str]] = {}
        for eff in unresolved:
            eid = str(eff.get("effect_id") or "")
            for acc in sorted(self._affected_accounts_for_effect(eff, store, live_flow_accounts)):
                seen = seen_per_acc.setdefault(acc, set())
                if eid and eid in seen:
                    continue
                if eid:
                    seen.add(eid)
                by_acc.setdefault(acc, []).append(eff)
        return by_acc

    def _load_operation_store_readonly(self) -> Optional[OperationStateStore]:
        if self.operation_store is not None:
            return self.operation_store
        db_path = OperationStateStore.resolve_db_path_read_only()
        if not db_path.exists():
            return None
        return OperationStateStore(db_path=db_path, read_only=True)

    def _load_unresolved_compensation_tasks(self) -> list[dict[str, Any]]:
        comp = self.compensation
        if comp is None:
            comp = CompensationService(storage=self.storage)
        if not comp.queue_file.exists():
            return []
        return list(comp.list_tasks(include_resolved=False))

    def _foreign_fx_gaps_for_account(
        self,
        account_id: str,
        op_store: Optional[OperationStateStore],
    ) -> list[dict[str, Any]]:
        gaps: list[dict[str, Any]] = []
        raw_flows = self.storage.get_raw_cash_flows(account=account_id)
        for raw in raw_flows:
            completed, _ = CompletedCashFlowFacts.validate(raw)
            if completed is None:
                continue
            if completed.currency == "CNY":
                continue
            fp = cash_flow_generated_fingerprint(completed)
            row_dict = {
                "record_id": completed.record_id,
                "flow_date": completed.flow_date.isoformat(),
                "exchange_rate": str(completed.exchange_rate),
                "cny_amount": str(completed.cny_amount),
                "generated_fingerprint": fp,
            }
            confirmation = (
                op_store.latest_fx_confirmation(completed.record_id)
                if op_store is not None
                else None
            )
            evaluation = evaluate_cash_flow_fx_confirmation(row_dict, confirmation)
            if not evaluation["valid"]:
                reason = str(evaluation.get("reason_code") or "fx_confirmation_missing")
                gaps.append({
                    "code": "FX_CONFIRMATION_MISSING" if reason == "fx_confirmation_missing" else "FX_CONFIRMATION_STALE",
                    "severity": "blocker",
                    "message": f"foreign cash_flow {completed.record_id} ({completed.currency}) has {reason}",
                    "details": {
                        "record_id": completed.record_id,
                        "currency": completed.currency,
                        "flow_date": completed.flow_date.isoformat(),
                        "reason_code": reason,
                        "mismatch_field": evaluation.get("mismatch_field"),
                    },
                })
        return gaps

    def get_status(
        self,
        *,
        accounts: Optional[List[str]] = None,
        run_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Compute full read-only sync status, per-account gaps, and group summaries."""
        now_utc = self.now_utc_factory()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        expected_nav_date = self.calendar.default_nav_date(run_date=run_date)

        backend = str(getattr(self.storage, "backend_name", "unknown"))
        schema_version, write_seq = self._schema_and_write_seq()
        latest_recovery = _find_latest_recovery_manifest(self.backup_root)

        meta_rows = self._load_accounts_metadata()
        if accounts is not None:
            allowed = {str(a).strip() for a in accounts if str(a).strip()}
            meta_rows = [row for row in meta_rows if row["account_id"] in allowed]

        effects_by_account = self._load_effects_by_account()
        op_store = self._load_operation_store_readonly()
        unresolved_comp_tasks = self._load_unresolved_compensation_tasks()
        comp_by_account: dict[str, list[dict[str, Any]]] = {}
        comp_seen: dict[str, set[str]] = {}
        for task in unresolved_comp_tasks:
            tid = str(task.get("task_id") or "")
            task_accounts: set[str] = set()
            primary_acc = str(task.get("account") or "").strip()
            if primary_acc:
                task_accounts.add(primary_acc)
            payload = task.get("payload")
            if isinstance(payload, dict):
                for target in payload.get("targets") or ():
                    if isinstance(target, dict):
                        ident_acc = str((target.get("identity") or {}).get("account") or "").strip()
                        tgt_acc = str((target.get("target") or {}).get("account") or "").strip()
                        if ident_acc:
                            task_accounts.add(ident_acc)
                        if tgt_acc:
                            task_accounts.add(tgt_acc)
            for acc in sorted(task_accounts):
                seen = comp_seen.setdefault(acc, set())
                if tid and tid in seen:
                    continue
                if tid:
                    seen.add(tid)
                comp_by_account.setdefault(acc, []).append(task)

        futu_profiles = self._futu_profiles()
        account_reports: list[dict[str, Any]] = []
        all_blockers: list[dict[str, Any]] = []
        report_by_account: dict[str, dict[str, Any]] = {}

        for row in sorted(meta_rows, key=lambda item: item["account_id"]):
            acc_id = row["account_id"]
            status = str(row.get("status") or "active")
            nav_enabled = bool(row.get("nav_enabled", True))
            gaps: list[dict[str, Any]] = []

            holdings_repo = getattr(self.storage, "holdings", None)
            if holdings_repo is not None and hasattr(holdings_repo, "list_holding_decimal_rows"):
                holding_rows = holdings_repo.list_holding_decimal_rows(account=acc_id)
                nonzero_rows = [
                    h for h in holding_rows
                    if parse_strict_decimal(h["quantity"], field_name="quantity") != 0
                ]
            else:
                nonzero_rows = [
                    {
                        "broker": h.broker,
                        "data_source": "manual",
                        "manual_snapshot_at_utc": None,
                        "online_sync_at_utc": None,
                    }
                    for h in self.storage.get_holdings(account=acc_id, include_empty=False)
                ]

            brokers = sorted({str(h.get("broker") or "") for h in nonzero_rows if h.get("broker")})
            derived_sync_mode = derive_account_sync_mode(
                acc_id,
                holding_brokers=brokers,
                futu_profiles=futu_profiles,
                evidence_store=self.evidence_store,
            )
            futu_managed = bool(self.evidence_store.manages_cash(acc_id) or acc_id in futu_profiles)

            # Dual-track freshness timestamps
            latest_receipt = self.evidence_store.latest(acc_id)
            receipt_observed = (
                ((latest_receipt or {}).get("source_metadata") or {}).get("observed_at_utc")
                if isinstance(latest_receipt, dict)
                else None
            )
            online_sync_at_utc = row.get("online_sync_at_utc") or receipt_observed
            manual_snapshot_at_utc = row.get("manual_snapshot_at_utc")
            if not manual_snapshot_at_utc:
                manual_times = [
                    str(h["manual_snapshot_at_utc"])
                    for h in nonzero_rows
                    if h.get("manual_snapshot_at_utc")
                ]
                if manual_times:
                    manual_snapshot_at_utc = max(manual_times)

            # Latest NAV & finality check
            latest_nav = self.storage.get_latest_nav(acc_id)
            latest_nav_date = latest_nav.date if latest_nav is not None else None
            latest_nav_finality = None
            nav_lag_days: Optional[int] = None
            nav_up_to_date = False
            if latest_nav is not None:
                finality_eval = evaluate_nav_finality(
                    dict(latest_nav.details or {}),
                    target_date=latest_nav.date,
                )
                latest_nav_finality = finality_eval.finality
                nav_lag_days = max(0, (expected_nav_date - latest_nav.date).days)
                nav_up_to_date = (latest_nav.date >= expected_nav_date) and finality_eval.eligible
                if not finality_eval.eligible and status == "active" and nav_enabled:
                    gaps.append({
                        "code": "NAV_NOT_FINAL",
                        "severity": "blocker",
                        "message": f"latest NAV on {latest_nav.date.isoformat()} is not final ({finality_eval.reason})",
                        "details": {
                            "date": latest_nav.date.isoformat(),
                            "reason": finality_eval.reason,
                        },
                    })
                elif latest_nav.date < expected_nav_date and status == "active" and nav_enabled:
                    gaps.append({
                        "code": "NAV_BEHIND_BUSINESS_DAY",
                        "severity": "warning",
                        "message": (
                            f"latest NAV date {latest_nav.date.isoformat()} is behind expected "
                            f"business day {expected_nav_date.isoformat()} by {nav_lag_days} day(s)"
                        ),
                        "details": {
                            "latest_nav_date": latest_nav.date.isoformat(),
                            "expected_nav_date": expected_nav_date.isoformat(),
                            "lag_days": nav_lag_days,
                        },
                    })
            elif status == "active" and nav_enabled and nonzero_rows:
                gaps.append({
                    "code": "NAV_MISSING",
                    "severity": "warning",
                    "message": f"active account {acc_id} has holdings but no NAV history yet",
                    "details": {"expected_nav_date": expected_nav_date.isoformat()},
                })

            # Futu online sync freshness
            futu_sync_status = "not_applicable"
            futu_sync_age_hours: Optional[float] = None
            if futu_managed and status == "active":
                if latest_receipt is not None and not latest_receipt.get("success"):
                    futu_sync_status = "failed"
                    gaps.append({
                        "code": "FUTU_SYNC_FAILED",
                        "severity": "blocker",
                        "message": f"latest Futu sync failed for account {acc_id}",
                        "details": {
                            "sync_run_id": latest_receipt.get("sync_run_id"),
                            "failure": latest_receipt.get("failure"),
                        },
                    })
                else:
                    parsed_online = _parse_utc(online_sync_at_utc)
                    if parsed_online is None:
                        futu_sync_status = "missing"
                        gaps.append({
                            "code": "FUTU_SYNC_MISSING",
                            "severity": "warning",
                            "message": f"Futu-managed account {acc_id} has no recorded online_sync_at_utc",
                            "details": {},
                        })
                    else:
                        futu_sync_age_hours = round(
                            max(0.0, (now_utc - parsed_online).total_seconds() / 3600.0),
                            2,
                        )
                        if futu_sync_age_hours > self.futu_sync_stale_hours:
                            futu_sync_status = "stale"
                            gaps.append({
                                "code": "FUTU_SYNC_STALE",
                                "severity": "warning",
                                "message": (
                                    f"Futu online sync is {futu_sync_age_hours}h old "
                                    f"(threshold {self.futu_sync_stale_hours}h)"
                                ),
                                "details": {
                                    "online_sync_at_utc": online_sync_at_utc,
                                    "age_hours": futu_sync_age_hours,
                                },
                            })
                        else:
                            futu_sync_status = "ok"

            # Manual snapshot freshness (when account holds non-Futu assets or is manual/hybrid)
            has_manual_track = derived_sync_mode in {"manual", "hybrid"} and any(
                str(h.get("data_source") or "") != "futu_sync" for h in nonzero_rows
            )
            manual_snapshot_status = "not_applicable"
            manual_snapshot_age_days: Optional[int] = None
            if has_manual_track and status == "active":
                parsed_manual = _parse_utc(manual_snapshot_at_utc)
                if parsed_manual is None:
                    manual_snapshot_status = "missing"
                    gaps.append({
                        "code": "MANUAL_SNAPSHOT_MISSING",
                        "severity": "warning",
                        "message": f"account {acc_id} has non-Futu holdings without manual_snapshot_at_utc",
                        "details": {},
                    })
                else:
                    manual_snapshot_age_days = max(0, int((now_utc - parsed_manual).total_seconds() // 86400))
                    if manual_snapshot_age_days > self.manual_snapshot_stale_days:
                        manual_snapshot_status = "stale"
                        gaps.append({
                            "code": "MANUAL_SNAPSHOT_STALE",
                            "severity": "warning",
                            "message": (
                                f"manual snapshot is {manual_snapshot_age_days} day(s) old "
                                f"(threshold {self.manual_snapshot_stale_days} days)"
                            ),
                            "details": {
                                "manual_snapshot_at_utc": manual_snapshot_at_utc,
                                "age_days": manual_snapshot_age_days,
                            },
                        })
                    else:
                        manual_snapshot_status = "ok"

            # Unresolved cash-flow effects
            acc_effects = effects_by_account.get(acc_id, [])
            applying_effects = [e for e in acc_effects if e.get("state") == "applying"]
            comp_effects = [e for e in acc_effects if e.get("state") == "compensation_pending"]
            other_unresolved = [
                e for e in acc_effects
                if e.get("state") not in {"applying", "compensation_pending"}
            ]
            for eff in applying_effects:
                gaps.append({
                    "code": "EFFECT_APPLYING_IN_PROGRESS",
                    "severity": "blocker",
                    "message": f"cash-flow effect {eff['effect_id']} is stuck in applying",
                    "details": {"effect_id": eff["effect_id"], "effect_kind": eff["effect_kind"]},
                })
            for eff in comp_effects:
                gaps.append({
                    "code": "EFFECT_COMPENSATION_PENDING",
                    "severity": "blocker",
                    "message": f"cash-flow effect {eff['effect_id']} requires compensation resolution",
                    "details": {
                        "effect_id": eff["effect_id"],
                        "compensation_task_id": eff.get("compensation_task_id"),
                    },
                })
            if other_unresolved:
                gaps.append({
                    "code": "EFFECT_UNRESOLVED",
                    "severity": "warning",
                    "message": f"{len(other_unresolved)} unresolved cash-flow effect(s) pending confirmation",
                    "details": {"effect_ids": [e["effect_id"] for e in other_unresolved]},
                })

            for task in comp_by_account.get(acc_id, []):
                gaps.append({
                    "code": "COMPENSATION_TASK_UNRESOLVED",
                    "severity": "blocker",
                    "message": f"unresolved compensation task {task['task_id']} ({task.get('operation_type')})",
                    "details": {
                        "task_id": task["task_id"],
                        "operation_type": task.get("operation_type"),
                        "status": task.get("status"),
                    },
                })

            # Foreign FX confirmation gaps
            fx_gaps = self._foreign_fx_gaps_for_account(acc_id, op_store)
            gaps.extend(fx_gaps)

            if status == "archived":
                gaps.append({
                    "code": "ACCOUNT_ARCHIVED",
                    "severity": "info",
                    "message": f"account {acc_id} is archived and excluded from scheduled NAV",
                    "details": {},
                })
            elif not nav_enabled:
                gaps.append({
                    "code": "ACCOUNT_NAV_DISABLED",
                    "severity": "info",
                    "message": f"account {acc_id} has nav_enabled=False and is excluded from scheduled NAV",
                    "details": {},
                })

            blocker_gaps = [g for g in gaps if g["severity"] == "blocker"]
            warning_gaps = [g for g in gaps if g["severity"] == "warning"]
            for g in blocker_gaps:
                all_blockers.append({"account_id": acc_id, **g})

            if status == "archived" or not nav_enabled:
                freshness = "disabled"
            elif blocker_gaps:
                freshness = "blocked"
            elif warning_gaps:
                freshness = "stale"
            else:
                freshness = "fresh"

            acc_report = {
                "account_id": acc_id,
                "display_name": row.get("display_name") or acc_id,
                "status": status,
                "nav_enabled": nav_enabled,
                "sync_mode": row.get("sync_mode") or "manual",
                "derived_sync_mode": derived_sync_mode,
                "futu_managed": futu_managed,
                "online_sync_at_utc": online_sync_at_utc,
                "manual_snapshot_at_utc": manual_snapshot_at_utc,
                "latest_nav_date": latest_nav_date.isoformat() if latest_nav_date else None,
                "latest_nav_finality": latest_nav_finality,
                "expected_nav_date": expected_nav_date.isoformat(),
                "nav_lag_days": nav_lag_days,
                "nav_up_to_date": nav_up_to_date,
                "futu_sync_status": futu_sync_status,
                "futu_sync_age_hours": futu_sync_age_hours,
                "manual_snapshot_status": manual_snapshot_status,
                "manual_snapshot_age_days": manual_snapshot_age_days,
                "unresolved_effect_count": len(acc_effects),
                "applying_effect_count": len(applying_effects),
                "compensation_pending_effect_count": len(comp_effects),
                "pending_fx_confirmation_count": len(fx_gaps),
                "valuation_freshness": freshness,
                "blocker_count": len(blocker_gaps),
                "warning_count": len(warning_gaps),
                "gaps": gaps,
            }
            account_reports.append(acc_report)
            report_by_account[acc_id] = acc_report

        # Group-level gap summaries (never sum or average NAV/returns!)
        group_summaries: list[dict[str, Any]] = []
        if getattr(self.storage, "backend_name", None) == "sqlite" and hasattr(self.storage, "groups"):
            for group in self.storage.groups.list_groups(include_archived=False):
                member_ids = list(group["account_ids"])
                member_dates = {
                    acc_id: (report_by_account.get(acc_id) or {}).get("latest_nav_date")
                    for acc_id in member_ids
                }
                non_null_dates = {d for d in member_dates.values() if d is not None}
                aligned_nav_date = (
                    next(iter(non_null_dates))
                    if member_ids and len(non_null_dates) == 1 and all(v is not None for v in member_dates.values())
                    else None
                )
                member_freshnesses = [
                    (report_by_account.get(acc_id) or {}).get("valuation_freshness", "missing")
                    for acc_id in member_ids
                ]
                member_gaps = {
                    acc_id: list((report_by_account.get(acc_id) or {}).get("gaps") or ())
                    for acc_id in member_ids
                    if (report_by_account.get(acc_id) or {}).get("gaps")
                }
                blocker_count = sum(
                    1
                    for g_list in member_gaps.values()
                    for g in g_list
                    if g.get("severity") == "blocker"
                )
                warning_count = sum(
                    1
                    for g_list in member_gaps.values()
                    for g in g_list
                    if g.get("severity") == "warning"
                )
                if blocker_count > 0:
                    group_status = "blocked"
                elif warning_count > 0 or (len(member_ids) > 1 and aligned_nav_date is None):
                    group_status = "stale"
                elif all(f == "fresh" for f in member_freshnesses) and member_ids:
                    group_status = "fresh"
                else:
                    group_status = "partial"
                group_summaries.append({
                    "group_id": group["group_id"],
                    "name": group["name"],
                    "account_ids": member_ids,
                    "composite_nav_supported": False,
                    "status": group_status,
                    "member_latest_nav_dates": member_dates,
                    "aligned_nav_date": aligned_nav_date,
                    "blocker_count": blocker_count,
                    "warning_count": warning_count,
                    "member_gaps": member_gaps,
                })

        return {
            "success": True,
            "read_only": True,
            "composite_nav_supported": False,
            "storage_backend": backend,
            "schema_version": schema_version,
            "write_seq": write_seq,
            "expected_nav_date": expected_nav_date.isoformat(),
            "checked_at_utc": now_utc.isoformat().replace("+00:00", "Z"),
            "latest_consistent_recovery": latest_recovery,
            "accounts": account_reports,
            "groups": group_summaries,
            "blockers": all_blockers,
            "summary": {
                "account_count": len(account_reports),
                "active_account_count": sum(1 for a in account_reports if a["status"] == "active"),
                "fresh_account_count": sum(1 for a in account_reports if a["valuation_freshness"] == "fresh"),
                "stale_account_count": sum(1 for a in account_reports if a["valuation_freshness"] == "stale"),
                "blocked_account_count": sum(1 for a in account_reports if a["valuation_freshness"] == "blocked"),
                "disabled_account_count": sum(1 for a in account_reports if a["valuation_freshness"] == "disabled"),
                "total_gaps": sum(len(a["gaps"]) for a in account_reports),
                "total_blockers": len(all_blockers),
                "composite_nav_supported": False,
            },
        }


__all__ = [
    "DEFAULT_FUTU_SYNC_STALE_HOURS",
    "DEFAULT_MANUAL_SNAPSHOT_STALE_DAYS",
    "SyncStatusService",
]
