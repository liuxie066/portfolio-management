"""Discovery, preview, and confirmed application of CASH holding effects."""
from __future__ import annotations

import getpass
import inspect
import socket
import uuid
from collections import defaultdict
from contextlib import ExitStack
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Callable, Dict, Optional

from src import config
from src.domain.broker_policy import (
    BrokerPolicyError,
    find_account_broker_conflicts,
    normalize_broker_identity,
)
from src.domain.cash_flow_contracts import (
    CompletedCashFlowFacts,
    RawCashFlowRecord,
)
from src.storage.sqlite.connection import validate_holding_quantity
from src.domain.holding_mutations import (
    HOLDING_REQUIRED_VALUE_FIELDS,
    HoldingTarget,
    canonical_holding,
    holding_owned_fields_match,
)
from src.models import (
    CASH_ASSET_ID,
    HKD_CASH_ASSET_ID,
    USD_CASH_ASSET_ID,
    AssetClass,
    AssetType,
    CashFlow,
    Holding,
)
from src.process_lock import account_lock_key, host_quiesce_shared, process_lock
from src.time_utils import bj_now_naive, bj_today

from .business_calendar_service import BusinessCalendarService
from .cash_flow_effect_store import (
    HASH_CONTRACT_VERSION,
    TERMINAL_STATES,
    UNRESOLVED_STATES,
    CashFlowEffectStore,
    sha256_json,
    verify_effect_source_digest,
)
from .compensation_service import (
    CompensationService,
    cash_flow_compensation_has_sqlite_evidence,
    cash_flow_compensation_lacks_backend_provenance,
    compensation_target_has_sqlite_evidence,
)
from .futu_sync_evidence import FutuSyncEvidenceStore
from .nav_finality import evaluate_nav_finality


MONEY_QUANT = Decimal("0.01")
CASH_ASSETS = {
    "CNY": CASH_ASSET_ID,
    "USD": USD_CASH_ASSET_ID,
    "HKD": HKD_CASH_ASSET_ID,
}
CASH_NAMES = {
    "CNY": "人民币现金",
    "USD": "美元现金",
    "HKD": "港币现金",
}
FUTU_BROKER = "富途"
_PROTECTED_INFLIGHT_STATES = frozenset({"applying", "compensation_pending"})
_FUTU_POSTING_CLAIMED_STATES = frozenset({
    "record_only",
    "applied",
    "applying",
    "compensation_pending",
})
_SQLITE_RECOVERY_CONFLICT_OP = "CASH_FLOW_EFFECT_SQLITE_RECOVERY_CONFLICT"


class CashFlowEffectConflictError(ValueError):
    """Structured conflict / guard error for cash-flow effect state transitions."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int = 409,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.status_code = int(status_code)
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "status_code": self.status_code,
            "error": str(self),
            **({"details": dict(self.details)} if self.details else {}),
        }


def observe_futu_cash_result(
    *,
    storage: Any,
    account: str,
    cash_result: Dict[str, Any],
) -> Dict[str, Any]:
    """Bridge an already-refreshed Futu observation into the SQLite workflow."""
    db_path = CashFlowEffectStore.resolve_db_path()
    configured_cutover = config.get("cash_flow.effects.cutover_date")
    if not db_path.exists() and not configured_cutover:
        return {"success": True, "status": "not_activated"}
    store = CashFlowEffectStore()
    store.assert_cutover(configured_cutover)
    return CashFlowEffectService(storage=storage, store=store).observe_futu_cash(
        account=account,
        cash_by_currency=dict(cash_result.get("cash_observations") or {}),
        account_id=cash_result.get("account_id"),
        profile_fingerprint=cash_result.get("profile_fingerprint"),
        source_name=str(cash_result.get("source") or "futu-openapi"),
    )


class CashFlowEffectService:
    """Fail-closed application boundary for every cash-flow CASH mutation."""

    def __init__(
        self,
        *,
        storage: Any,
        store: Optional[CashFlowEffectStore] = None,
        calendar: Optional[BusinessCalendarService] = None,
        futu_provider_factory: Optional[Callable[[str], Any]] = None,
        compensation: Optional[CompensationService] = None,
    ):
        self.storage = storage
        self.store = store or CashFlowEffectStore()
        self.calendar = calendar or BusinessCalendarService.from_config()
        self.futu_provider_factory = futu_provider_factory or self._default_futu_provider
        self.compensation = compensation or CompensationService(storage=storage)
        self._nav_history_cache: dict[str, bool] = {}
        self._current_flow_accounts_cache: Optional[dict[str, str]] = None

    @staticmethod
    def _default_futu_provider(account: str) -> Any:
        from .futu_balance_sync_service import FutuOpenApiBalanceProvider

        return FutuOpenApiBalanceProvider.from_account(account)

    @staticmethod
    def _decimal(value: Any) -> Decimal:
        try:
            result = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"invalid decimal amount: {value!r}") from exc
        if not result.is_finite():
            raise ValueError(f"amount must be finite: {value!r}")
        return result

    @classmethod
    def _money(cls, value: Any) -> str:
        return format(
            cls._decimal(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
            "f",
        )

    @staticmethod
    def _identity(asset_id: str, account: str, broker: str) -> str:
        return f"{asset_id}|{account}|{broker}"

    @staticmethod
    def _identity_payload(asset_id: str, account: str, broker: str) -> Dict[str, str]:
        return {"asset_id": asset_id, "account": account, "broker": broker}

    @classmethod
    def _holding_payload(cls, holding: Optional[Holding]) -> Dict[str, Any]:
        if holding is None:
            return {"record_id": None, "quantity": "0.00"}
        return {
            "record_id": holding.record_id,
            "asset_id": holding.asset_id,
            "account": holding.account,
            "broker": holding.broker or "",
            "quantity": cls._money(holding.quantity),
        }

    @classmethod
    def _holding_hash(cls, holding: Optional[Holding]) -> str:
        return sha256_json(cls._holding_payload(holding))

    @staticmethod
    def _operator_context(run_id: Optional[str] = None) -> Dict[str, Any]:
        return {
            "method": "local_cli",
            "trusted_identity": False,
            "confirmed_at": bj_now_naive().isoformat(),
            "run_id": run_id or f"cash-flow-{uuid.uuid4().hex}",
            "hostname": socket.gethostname(),
            "local_username": getpass.getuser(),
        }

    @staticmethod
    def _exchange_rate_text(value: Decimal) -> str:
        # Preserve exact Decimal digits while matching historical float-backed
        # canonical formatting (e.g. 1 -> "1.0", 7.20 -> "7.2") so existing
        # cash_flow_effects source_hash digests remain stable across backends.
        text = format(value, "f")
        if "." in text:
            text = text.rstrip("0")
            if text.endswith("."):
                text += "0"
            return text
        return f"{text}.0"

    @staticmethod
    def _flow_record_id(flow: Any) -> str:
        return str(getattr(flow, "record_id", None) or "")

    @staticmethod
    def _flow_account(flow: Any) -> str:
        if isinstance(flow, RawCashFlowRecord):
            return str(flow.raw_fields.get("account") or "")
        return str(getattr(flow, "account", None) or "")

    @staticmethod
    def load_authoritative_cash_flows(storage: Any) -> list[Any]:
        # Prefer raw exact cash-flow records so high-precision Decimal exchange
        # rates and amounts are validated directly via CompletedCashFlowFacts
        # without lossy float projection through CashFlow.
        storage_dict = getattr(storage, "__dict__", {})
        if "get_cash_flows" not in storage_dict or "get_raw_cash_flows" in storage_dict:
            get_raw = getattr(storage, "get_raw_cash_flows", None)
            if callable(get_raw):
                try:
                    sig = inspect.signature(get_raw)
                    account_param = sig.parameters.get("account")
                    can_read_all = (
                        account_param is None
                        or account_param.default is not inspect.Parameter.empty
                    )
                except (TypeError, ValueError):
                    can_read_all = True
                if can_read_all:
                    return list(get_raw())
        return list(storage.get_cash_flows())

    def _load_authoritative_cash_flows(self) -> list[Any]:
        return self.load_authoritative_cash_flows(self.storage)

    @classmethod
    def source_from_cash_flow_facts(
        cls,
        facts: CompletedCashFlowFacts,
    ) -> Dict[str, Any]:
        if not facts.record_id:
            raise ValueError("cash_flow record_id is required")
        return {
            "record_id": str(facts.record_id),
            "flow_date": facts.flow_date.isoformat(),
            "account": facts.account,
            "broker": facts.broker,
            "currency": facts.currency,
            "flow_type": facts.flow_type,
            "signed_amount": cls._money(facts.amount),
            "cny_amount": cls._money(facts.cny_amount),
            "exchange_rate": cls._exchange_rate_text(facts.exchange_rate),
            "dedup_key": facts.dedup_key,
            "source": facts.source,
            "remark": facts.remark,
            "updated_at": cls._source_value(facts.updated_at),
        }

    @classmethod
    def source_from_cash_flow(
        cls,
        flow: CashFlow | RawCashFlowRecord | CompletedCashFlowFacts,
    ) -> Dict[str, Any]:
        if isinstance(flow, CompletedCashFlowFacts):
            facts = flow
        elif isinstance(flow, RawCashFlowRecord):
            facts = CompletedCashFlowFacts.require(flow)
        else:
            facts = CompletedCashFlowFacts.require(
                RawCashFlowRecord.from_cash_flow(flow)
            )
        return cls.source_from_cash_flow_facts(facts)

    @classmethod
    def _raw_source(
        cls,
        flow: CashFlow | RawCashFlowRecord | CompletedCashFlowFacts,
    ) -> Dict[str, Any]:
        if isinstance(flow, RawCashFlowRecord):
            fields = flow.canonical_fields()
            return {
                "record_id": str(flow.record_id or ""),
                "flow_date": cls._source_value(fields.get("flow_date")),
                "account": cls._source_value(fields.get("account")),
                "broker": cls._source_value(fields.get("broker")),
                "currency": cls._source_value(fields.get("currency")),
                "flow_type": cls._source_value(fields.get("flow_type")),
                "signed_amount": cls._source_value(fields.get("amount")),
                "cny_amount": cls._source_value(fields.get("cny_amount")),
                "exchange_rate": cls._source_value(fields.get("exchange_rate")),
                "dedup_key": cls._source_value(fields.get("dedup_key")),
                "source": cls._source_value(fields.get("source")),
                "remark": cls._source_value(fields.get("remark")),
                "updated_at": cls._source_value(fields.get("updated_at")),
            }
        return {
            "record_id": str(flow.record_id or ""),
            "flow_date": cls._source_value(flow.flow_date),
            "account": cls._source_value(flow.account),
            "broker": cls._source_value(flow.broker),
            "currency": cls._source_value(flow.currency),
            "flow_type": cls._source_value(flow.flow_type),
            "signed_amount": cls._source_value(flow.amount),
            "cny_amount": cls._source_value(flow.cny_amount),
            "exchange_rate": cls._source_value(flow.exchange_rate),
            "dedup_key": cls._source_value(flow.dedup_key),
            "source": cls._source_value(flow.source),
            "remark": cls._source_value(flow.remark),
            "updated_at": cls._source_value(flow.updated_at),
        }

    @classmethod
    def _valid_effect_source(cls, source: Dict[str, Any]) -> bool:
        """Use the existing financial contract, including canonical field shape."""
        try:
            fields = {key: value for key, value in source.items()
                      if key not in {"record_id", "signed_amount"}}
            fields["amount"] = source["signed_amount"]
            facts = CompletedCashFlowFacts.require(RawCashFlowRecord(
                record_id=source["record_id"], raw_fields=fields,
            ))
            return cls.source_from_cash_flow_facts(facts) == source
        except (ValueError, TypeError, KeyError):
            return False

    def audit_timestamp_proof(
        self, parent: Dict[str, Any], source: Dict[str, Any], mode: str,
    ) -> Optional[Dict[str, Any]]:
        """Prove an audit-only version can retain an already completed outcome.

        A terminal state alone is not proof. Follow explicit inherited links to
        a matching original confirmation/completion event, without synthesizing
        a new confirmation or treating compensation/observations as application.
        """
        def eligible(effect):
            stored = effect.get("source") or {}
            return (
                effect.get("effect_kind") == "cash_flow"
                and effect.get("state") in TERMINAL_STATES
                and effect.get("mode") == mode
                and effect.get("hash_contract_version") == HASH_CONTRACT_VERSION
                and not effect.get("compensation_task_id")
                and all(effect.get(key) == stored.get(key) for key in (
                    "record_id", "account", "broker", "currency", "flow_date", "signed_amount",
                ))
                and self._valid_effect_source(stored)
                and effect.get("source_hash") == sha256_json({
                    "contract": HASH_CONTRACT_VERSION, "source": stored,
                })
                and {k: v for k, v in stored.items() if k != "updated_at"}
                == {k: v for k, v in source.items() if k != "updated_at"}
            )

        if (not self._valid_effect_source(source) or not eligible(parent)
                or parent["source"].get("updated_at") == source.get("updated_at")):
            return None
        effect = parent
        evidence = []
        while True:
            if not eligible(effect) or effect["state"] != parent["state"]:
                return None
            confirmation = effect.get("confirmation") or {}
            if (not confirmation.get("confirmed_at") or not confirmation.get("run_id")
                    or not effect.get("preview_hash")):
                return None
            events = self.store.list_events(effect["effect_id"])
            if confirmation.get("kind") == "audit_timestamp_inherited":
                previous = self.store.get_previous_version(effect)
                if (not previous or previous["effect_id"] != confirmation.get("parent_effect_id")
                        or previous["version"] + 1 != effect["version"]):
                    return None
                expected = {**(previous.get("confirmation") or {}),
                            "kind": "audit_timestamp_inherited",
                            "parent_effect_id": previous["effect_id"],
                            "completion_effect_id": confirmation.get("completion_effect_id")}
                if confirmation != expected:
                    return None
                if any(effect.get(key) != previous.get(key) for key in (
                    "preview_hash", "before", "targets", "target_source", "warnings",
                )):
                    return None
                event = next((event for event in events if
                              event["event_type"] == "audit_timestamp_inherited"
                              and event["payload"].get("parent_effect_id") == previous["effect_id"]
                              and event["payload"].get("completion_effect_id") == confirmation.get("completion_effect_id")
                              and event["payload"].get("source_hash") == effect["source_hash"]), None)
                if event is None:
                    return None
                evidence.append({"effect": effect, "event": event})
                effect = previous
                continue
            if confirmation.get("kind"):
                return None
            completion_type = "applied" if effect["state"] == "applied" else "record_only_confirmed"
            event = next((event for event in events if
                          event["event_type"] == completion_type
                          and event["payload"].get("preview_hash") == effect["preview_hash"]), None)
            if event is None:
                return None
            evidence.append({"effect": effect, "event": event})
            anchor = effect["effect_id"]
            if any(item["effect"]["confirmation"].get("completion_effect_id") != anchor
                   for item in evidence[:-1]):
                return None
            return {"parent_effect_id": parent["effect_id"],
                    "completion_effect_id": anchor, "state": parent["state"],
                    "proof_digest": sha256_json(evidence)}

    @staticmethod
    def _source_value(value: Any) -> Any:
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        if isinstance(value, Decimal):
            return format(value, "f")
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    def _has_nav_history(self, account: str) -> bool:
        if account in self._nav_history_cache:
            return self._nav_history_cache[account]
        getter = getattr(self.storage, "get_nav_history", None)
        if not callable(getter):
            self._nav_history_cache[account] = False
            return False
        rows = getter(account, days=9999, fresh=True)
        result = bool(rows)
        self._nav_history_cache[account] = result
        return result

    def _previous_nav_is_final(self, account: str, flow_date: date) -> bool:
        if not self._has_nav_history(account):
            return True
        previous_day = self.calendar.previous_business_day(before=flow_date)
        getter = getattr(self.storage, "get_nav_on_date", None)
        if not callable(getter):
            return False
        nav = getter(account, previous_day)
        if nav is None:
            return False
        return evaluate_nav_finality(
            getattr(nav, "details", None),
            target_date=previous_day,
        ).eligible

    def _initial_state(self, source: Dict[str, Any], mode: str) -> str:
        flow_date = date.fromisoformat(source["flow_date"])
        if flow_date > bj_today():
            return "scheduled"
        if mode == "apply" and not self._previous_nav_is_final(
            source["account"],
            flow_date,
        ):
            return "scheduled"
        return "pending"

    def initialize_fingerprints(self, *, account: Optional[str] = None) -> Dict[str, Any]:
        """Explicit init-time acknowledgement of current CASH baselines."""
        holdings = self.storage.get_cash_holdings_fresh(account=account)
        return self.initialize_fingerprints_from_holdings(
            holdings,
            account=account,
        )

    def initialize_fingerprints_from_holdings(
        self,
        holdings: list[Holding],
        *,
        account: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist baselines from the complete read performed before DB creation."""
        rows = [
            holding for holding in holdings
            if holding.asset_id in set(CASH_ASSETS.values())
            and holding.asset_type == AssetType.CASH
            and (account is None or holding.account == account)
        ]
        for holding in rows:
            identity = self._identity(
                holding.asset_id,
                holding.account,
                holding.broker or "",
            )
            self.store.confirm_fingerprint(
                holding_identity=identity,
                holding_record_id=holding.record_id,
                amount=self._money(holding.quantity),
                confirmation_hash=self._holding_hash(holding),
                effect_id=None,
            )
        return {
            "success": True,
            "account": account,
            "confirmed_baselines": len(rows),
        }

    def initialize_from_snapshot(
        self,
        *,
        flows: list[Any],
        holdings: list[Holding],
    ) -> Dict[str, Any]:
        """Commit init baselines and the first scan from complete source reads."""
        self._current_flow_accounts_cache = {
            self._flow_record_id(flow): self._flow_account(flow)
            for flow in flows
            if self._flow_record_id(flow)
        }
        with process_lock("cash-flow-effects:scanner"):
            with self.store.transaction():
                baselines = self.initialize_fingerprints_from_holdings(holdings)
                run_id = self.store.begin_scan(scope="all")
                scan = self._commit_scan(
                    flows=flows,
                    holdings=holdings,
                    account=None,
                    scan_run_id=run_id,
                    enqueue_receipts=False,
                )
        effects = self.list_effects(
            latest_only=True,
            states=UNRESOLVED_STATES,
        )
        return {
            "success": True,
            "baselines": baselines,
            "scan": scan,
            "effects": effects,
            "count": len(effects),
        }

    def scan(
        self,
        *,
        account: Optional[str] = None,
        enqueue_receipts: bool = False,
        cash_flow_dataset: Any = None,
    ) -> Dict[str, Any]:
        """Complete Feishu scan; partial reads never become successful runs."""
        scope = account or "all"
        with process_lock("cash-flow-effects:scanner"):
            self._nav_history_cache.clear()
            previous_scan = self.store.latest_scan(scope=scope)
            try:
                if cash_flow_dataset is None:
                    # Nonofficial scanner workflows retain their own complete
                    # source read. Official NAV gates pass the already-frozen
                    # run dataset and must not perform a second cash-flow read.
                    flows = self._load_authoritative_cash_flows()
                else:
                    if account is None:
                        raise ValueError(
                            "cash_flow_dataset requires an account-scoped effect scan"
                        )
                    if cash_flow_dataset.account != account:
                        raise ValueError(
                            "cash_flow_dataset account does not match effect scan scope"
                        )
                    if cash_flow_dataset.blockers:
                        raise ValueError(
                            "cash_flow_dataset blockers prevent effect scan"
                        )
                    flows = list(cash_flow_dataset.completed_rows)
                self._current_flow_accounts_cache = {
                    self._flow_record_id(flow): self._flow_account(flow)
                    for flow in flows
                    if self._flow_record_id(flow)
                }
                holdings = self.storage.get_cash_holdings_fresh(account=account)
                with self.store.transaction():
                    run_id = self.store.begin_scan(scope=scope)
                    result = self._commit_scan(
                        flows=flows,
                        holdings=holdings,
                        account=account,
                        scan_run_id=run_id,
                        enqueue_receipts=enqueue_receipts,
                    )
                    if (
                        enqueue_receipts
                        and previous_scan
                        and previous_scan.get("status") == "failed"
                    ):
                        self.store.enqueue_receipt(
                            receipt_key=f"scan-recovered:{run_id}",
                            receipt_type="runtime_recovered",
                            scan_run_id=run_id,
                            payload={
                                "scope": scope,
                                "scan_run_id": run_id,
                                "occurred_at": result["scan_run"]["completed_at"],
                            },
                        )
                return result
            except Exception as exc:
                with self.store.transaction():
                    failed_run_id = self.store.begin_scan(scope=scope)
                    failed_scan = self.store.finish_scan(
                        failed_run_id,
                        status="failed",
                        error=str(exc),
                    )
                    if (
                        enqueue_receipts
                        and (
                            not previous_scan
                            or previous_scan.get("status") != "failed"
                        )
                    ):
                        self.store.enqueue_receipt(
                            receipt_key=f"scan-error:{failed_run_id}",
                            receipt_type="runtime_error",
                            scan_run_id=failed_run_id,
                            payload={
                                "scope": scope,
                                "scan_run_id": failed_run_id,
                                "error": str(exc),
                                "occurred_at": failed_scan["completed_at"],
                            },
                        )
                raise

    def _commit_scan(
        self,
        *,
        flows: list[CashFlow],
        holdings: list[Holding],
        account: Optional[str],
        scan_run_id: str,
        enqueue_receipts: bool,
    ) -> Dict[str, Any]:
        cutover = self.store.assert_cutover(
            config.get("cash_flow.effects.cutover_date")
        )
        added = changed = deleted = blocked = 0
        seen_records: set[str] = set()
        changed_effect_ids: list[str] = []

        for flow in flows:
            raw_source = self._raw_source(flow)
            record_id = self._flow_record_id(flow)
            if record_id:
                seen_records.add(record_id)
            latest = self.store.get_latest_for_record(record_id)
            if (
                account
                and raw_source.get("account") != account
                and (latest or {}).get("account") != account
            ):
                continue
            try:
                source = self.source_from_cash_flow(flow)
                mode = (
                    "record_only"
                    if date.fromisoformat(source["flow_date"]) < cutover
                    else "apply"
                )
                error = None
            except Exception as exc:
                source = raw_source
                mode = "apply"
                error = str(exc)
                blocked += 1
            source_hash = sha256_json({
                "contract": HASH_CONTRACT_VERSION,
                "source": source,
            })
            if latest and latest["source_hash"] == source_hash:
                self._verified_effect_source(latest)
            if (
                latest and latest["state"] in {"applied", "record_only"}
                and latest["source_hash"] == source_hash
            ):
                continue
            # Unresolved effects and changed sources still require live finality.
            desired_state = "blocked" if error is not None else self._initial_state(source, mode)
            if latest and latest["source_hash"] == source_hash:
                if (
                    latest["state"] == "scheduled"
                    and desired_state == "pending"
                ):
                    self.store.update_effect(
                        latest["effect_id"],
                        state="pending",
                        event_type="scheduled_activated",
                        expected_states={"scheduled"},
                    )
                    changed_effect_ids.append(latest["effect_id"])
                    changed += 1
                continue
            if latest and latest["state"] in _PROTECTED_INFLIGHT_STATES:
                if self._defer_source_change(
                    latest,
                    new_source_hash=source_hash,
                    new_source=source,
                ):
                    changed_effect_ids.append(latest["effect_id"])
                    changed += 1
                continue
            proof = self.audit_timestamp_proof(latest, source, mode) if latest else None
            if proof is not None:
                self.store.inherit_audit_completion(parent=latest, source=source, proof=proof)
                # The new source version is auditable, but is not a new cash
                # operation/discovery requiring an actionable receipt.
                changed += 1
                continue
            effect = self.store.create_version(
                source=source,
                source_hash=source_hash,
                state=desired_state,
                mode=mode,
            )
            changed_effect_ids.append(effect["effect_id"])
            if error:
                self.store.update_effect(
                    effect["effect_id"],
                    fields={"last_error": error},
                    event_type="blocked",
                    event_payload={"error": error},
                    expected_states={"blocked"},
                )
            if latest:
                changed += 1
            else:
                added += 1

        for latest in self.store.list_effects(account=account, latest_only=True):
            if latest["effect_kind"] != "cash_flow":
                continue
            if latest["record_id"] in seen_records:
                continue
            previous_source = self._verified_effect_source(latest)
            if previous_source.get("deleted"):
                continue
            deletion_source = {
                **previous_source,
                "deleted": True,
                "signed_amount": "0.00",
                "previous_source_hash": latest["source_hash"],
            }
            deletion_hash = sha256_json({
                "contract": HASH_CONTRACT_VERSION,
                "source": deletion_source,
            })
            if latest["state"] in _PROTECTED_INFLIGHT_STATES:
                if self._defer_source_change(
                    latest,
                    new_source_hash=deletion_hash,
                    new_source=deletion_source,
                ):
                    changed_effect_ids.append(latest["effect_id"])
                    deleted += 1
                continue
            mode = (
                "apply"
                if latest["state"] == "applied" and latest["mode"] == "apply"
                else "record_only"
            )
            deletion_effect = self.store.create_version(
                source=deletion_source,
                source_hash=deletion_hash,
                state="pending",
                mode=mode,
                event_type="deletion_discovered",
            )
            changed_effect_ids.append(deletion_effect["effect_id"])
            deleted += 1

        holding_changes, holding_effect_ids = self._scan_holding_fingerprints(
            holdings=holdings,
            account=account,
        )
        changed_effect_ids.extend(holding_effect_ids)
        changed += holding_changes
        digest_payload = {
            "cash_flows": sorted(
                (self._flow_record_id(flow), self._raw_source(flow)) for flow in flows
            ),
            "cash_holdings": sorted(
                (
                    holding.record_id or "",
                    self._holding_payload(holding),
                )
                for holding in holdings
                if holding.asset_id in set(CASH_ASSETS.values())
                and holding.asset_type == AssetType.CASH
            ),
        }
        digest = sha256_json(digest_payload)
        scan = self.store.finish_scan(
            scan_run_id,
            status="completed",
            source_record_count=len(flows),
            source_digest=digest,
            added_count=added,
            changed_count=changed,
            deleted_count=deleted,
            blocked_count=blocked,
        )
        if enqueue_receipts and (added or deleted or blocked or changed_effect_ids):
            effect_summaries = []
            for effect_id in dict.fromkeys(changed_effect_ids):
                effect = self.store.get_effect(effect_id)
                if effect:
                    effect_summaries.append({
                        "effect_id": effect["effect_id"],
                        "effect_kind": effect["effect_kind"],
                        "account": effect["account"],
                        "flow_date": effect["flow_date"],
                        "broker": effect["broker"],
                        "currency": effect["currency"],
                        "signed_amount": effect["signed_amount"],
                        "state": effect["state"],
                        "observed_amount": effect["source"].get("observed_amount"),
                        "last_confirmed_amount": effect["source"].get("last_confirmed_amount"),
                    })
            self.store.enqueue_receipt(
                receipt_key=f"scan:{digest}",
                receipt_type="discovery",
                scan_run_id=scan_run_id,
                payload={
                    "scope": account or "all",
                    "added": added,
                    "changed": changed,
                    "deleted": deleted,
                    "blocked": blocked,
                    "scan_digest": digest,
                    "pending_count": max(blocked, sum(
                        item["state"] in UNRESOLVED_STATES for item in effect_summaries
                    )),
                    "effect_kinds": sorted({item["effect_kind"] for item in effect_summaries}),
                    "effects": effect_summaries[:10],
                },
            )
        return {
            "success": True,
            "scan_run": scan,
            "added": added,
            "changed": changed,
            "deleted": deleted,
            "blocked": blocked,
            "source_digest": digest,
        }

    def _scan_holding_fingerprints(
        self,
        *,
        holdings: list[Holding],
        account: Optional[str],
    ) -> tuple[int, list[str]]:
        cash_holdings = {
            self._identity(item.asset_id, item.account, item.broker or ""): item
            for item in holdings
            if item.asset_id in set(CASH_ASSETS.values())
            and item.asset_type == AssetType.CASH
        }
        known = {
            row["holding_identity"]: row
            for row in self.store.list_fingerprints(account=account)
        }
        compensation_identities = {
            self._identity(
                str(target.get("asset_id") or ""),
                str(target.get("account") or ""),
                str(target.get("broker") or ""),
            )
            for effect in self.store.list_effects(
                latest_only=True,
                states=_PROTECTED_INFLIGHT_STATES,
            )
            for target in (effect.get("targets") or [])
            if isinstance(target, dict)
        }
        # An active cash-flow effect is the authority over its holding identity's
        # baseline ONLY for the drift it explains (deposit/withdraw reflected by a
        # manual holdings edit). For those identities we defer holding-drift
        # reconciliation so the cash-flow confirmation decides apply_delta vs
        # already_reflected against an un-bumped baseline (otherwise the drift
        # scan would auto-accept and reset the baseline, hiding the pre-deposit
        # amount and double-applying). Drift NOT explained by the cash flow (e.g.
        # an unrelated manual cash change on the same identity) still falls
        # through to external-change handling.
        active_cash_flow_net: dict[str, Decimal] = defaultdict(Decimal)
        active_cash_flow_identities: set[str] = set()
        for effect in self.store.list_effects(
            latest_only=True,
            states=UNRESOLVED_STATES,
        ):
            if effect["effect_kind"] != "cash_flow":
                continue
            source = self._verified_effect_source(effect)
            currency = str(source.get("currency") or "").upper()
            if currency not in CASH_ASSETS:
                continue
            identity = self._identity(
                CASH_ASSETS[currency], source["account"], source["broker"]
            )
            active_cash_flow_identities.add(identity)
            if effect["state"] == "blocked":
                previous = self.store.get_previous_applied(effect["effect_id"])
                if previous is not None:
                    self._verified_effect_source(previous)
                try:
                    for operation_source, delta in self._cash_flow_operations(effect):
                        op_ccy = str(operation_source.get("currency") or "").upper()
                        if op_ccy not in CASH_ASSETS:
                            continue
                        op_identity = self._identity(
                            CASH_ASSETS[op_ccy],
                            operation_source["account"],
                            operation_source["broker"],
                        )
                        active_cash_flow_identities.add(op_identity)
                        active_cash_flow_net[op_identity] += self._decimal(delta)
                except (TypeError, ValueError):
                    continue
            else:
                for operation_source, delta in self._cash_flow_operations(effect):
                    op_ccy = str(operation_source.get("currency") or "").upper()
                    if op_ccy not in CASH_ASSETS:
                        continue
                    op_identity = self._identity(
                        CASH_ASSETS[op_ccy],
                        operation_source["account"],
                        operation_source["broker"],
                    )
                    active_cash_flow_identities.add(op_identity)
                    active_cash_flow_net[op_identity] += self._decimal(delta)
        changed = 0
        changed_effect_ids: list[str] = []
        for identity in sorted(set(cash_holdings) | set(known)):
            holding = cash_holdings.get(identity)
            observed_hash = self._holding_hash(holding)
            observed_amount = self._money(holding.quantity if holding else 0)
            fingerprint = known.get(identity)
            self.store.observe_fingerprint(
                holding_identity=identity,
                holding_record_id=holding.record_id if holding else None,
                amount=observed_amount,
                observation_hash=observed_hash,
            )
            if holding is not None and holding.asset_id == CASH_ASSET_ID and holding.broker == FUTU_BROKER:
                proof = FutuSyncEvidenceStore().cash_write(holding.account)
                if (
                    proof and proof.get("status") == "verified"
                    and proof.get("target") == holding.quantity
                    and proof.get("record_id") == holding.record_id
                    and holding.currency == "CNY"
                ):
                    self.store.confirm_fingerprint(
                        holding_identity=identity, holding_record_id=holding.record_id,
                        amount=observed_amount, confirmation_hash=observed_hash,
                        effect_id=f"futu:{proof['snapshot_id']}",
                    )
                    fingerprint = self.store.get_fingerprint(identity)
            if identity in compensation_identities:
                # A partially applied target belongs to the compensation
                # workflow, not to holding-drift reconciliation.
                continue
            if identity in active_cash_flow_identities:
                confirmed = (
                    fingerprint.get("last_confirmed_amount")
                    if fingerprint
                    else None
                )
                net = active_cash_flow_net.get(identity, Decimal("0"))
                if (
                    confirmed is not None
                    and self._money(observed_amount)
                    == self._money(self._decimal(confirmed) + net)
                ):
                    # Drift is fully explained by the active cash-flow effect;
                    # it owns this baseline.
                    continue
                # Otherwise the drift has a residual not explained by the cash
                # flow -> fall through to external-change handling.
            if fingerprint and fingerprint.get("last_confirmed_hash") == observed_hash:
                latest = self.store.get_latest_for_record(
                    f"holding:{identity}",
                    effect_kind="cash_holding_external_change",
                )
                if latest and latest["state"] in _PROTECTED_INFLIGHT_STATES:
                    if self._defer_source_change(
                        latest,
                        new_source_hash=f"observation_matches:{observed_hash}",
                        new_source={
                            "observed_amount": observed_amount,
                            "observed_hash": observed_hash,
                            "reason": "observation_matches_during_inflight",
                        },
                    ):
                        changed_effect_ids.append(latest["effect_id"])
                        changed += 1
                    continue
                resolvable_states = UNRESOLVED_STATES - _PROTECTED_INFLIGHT_STATES
                if latest and latest["state"] in resolvable_states:
                    self.store.update_effect(
                        latest["effect_id"],
                        state="applied",
                        event_type="resolved_by_observation",
                        expected_states=resolvable_states,
                    )
                    changed_effect_ids.append(latest["effect_id"])
                    changed += 1
                continue
            if not fingerprint or not fingerprint.get("last_confirmed_hash"):
                previous_amount = None
            else:
                previous_amount = fingerprint.get("last_confirmed_amount")
            asset_id, row_account, broker = identity.split("|", 2)
            currency = asset_id.split("-", 1)[0]
            existing_external = self.store.get_latest_for_record(
                f"holding:{identity}",
                effect_kind="cash_holding_external_change",
            )
            existing_external_source = (
                self._verified_effect_source(existing_external)
                if existing_external is not None
                else None
            )
            source = {
                "record_id": f"holding:{identity}",
                "holding_identity": identity,
                "holding_record_id": holding.record_id if holding else None,
                "flow_date": (
                    existing_external["flow_date"]
                    if existing_external is not None
                    and existing_external_source is not None
                    and existing_external_source.get("observed_hash")
                    == observed_hash
                    else bj_today().isoformat()
                ),
                "account": row_account,
                "broker": broker,
                "currency": currency,
                "signed_amount": "0.00",
                "observed_amount": observed_amount,
                "observed_hash": observed_hash,
                "last_confirmed_amount": previous_amount,
            }
            source_hash = sha256_json({
                "contract": HASH_CONTRACT_VERSION,
                "source": source,
            })
            if broker != FUTU_BROKER:
                if (
                    existing_external
                    and existing_external["state"] in _PROTECTED_INFLIGHT_STATES
                ):
                    if existing_external["source_hash"] != source_hash:
                        if self._defer_source_change(
                            existing_external,
                            new_source_hash=source_hash,
                            new_source=source,
                        ):
                            changed_effect_ids.append(existing_external["effect_id"])
                            changed += 1
                    continue
                confirmation = {
                    "method": "automatic_policy",
                    "policy": "non_futu_manual_holding_authority",
                    "confirmed_at": bj_now_naive().isoformat(),
                }
                if (
                    existing_external
                    and existing_external["source_hash"] == source_hash
                ):
                    accepted = self.store.update_effect(
                        existing_external["effect_id"],
                        state="record_only",
                        fields={
                            "target_source": None,
                            "before_json": None,
                            "targets_json": None,
                            "preview_hash": None,
                            "warnings_json": None,
                            "confirmation_json": confirmation,
                            "compensation_task_id": None,
                            "last_error": None,
                        },
                        event_type="manual_baseline_auto_accepted",
                        event_payload={"holding_identity": identity},
                        expected_states=(
                            TERMINAL_STATES
                            | (UNRESOLVED_STATES - _PROTECTED_INFLIGHT_STATES)
                        ),
                    )
                    changed_effect_ids.append(accepted["effect_id"])
                    changed += 1
                else:
                    accepted = self.store.create_version(
                        source=source,
                        source_hash=source_hash,
                        state="record_only",
                        mode="record_only",
                        effect_kind="cash_holding_external_change",
                        event_type="manual_baseline_auto_accepted",
                    )
                    accepted = self.store.update_effect(
                        accepted["effect_id"],
                        fields={"confirmation_json": confirmation},
                        event_type="manual_baseline_confirmed",
                        event_payload={"holding_identity": identity},
                        expected_states={"record_only"},
                    )
                    changed_effect_ids.append(accepted["effect_id"])
                    changed += 1
                self.store.confirm_fingerprint(
                    holding_identity=identity,
                    holding_record_id=holding.record_id if holding else None,
                    amount=observed_amount,
                    confirmation_hash=observed_hash,
                    effect_id=accepted["effect_id"],
                )
                continue
            if (
                existing_external
                and existing_external["source_hash"] == source_hash
            ):
                continue
            if (
                existing_external
                and existing_external["state"] in _PROTECTED_INFLIGHT_STATES
            ):
                if self._defer_source_change(
                    existing_external,
                    new_source_hash=source_hash,
                    new_source=source,
                ):
                    changed_effect_ids.append(existing_external["effect_id"])
                    changed += 1
                continue
            external_effect = self.store.create_version(
                source=source,
                source_hash=source_hash,
                state="pending",
                mode="apply",
                effect_kind="cash_holding_external_change",
                event_type="external_holding_change",
            )
            changed_effect_ids.append(external_effect["effect_id"])
            changed += 1
        return changed, changed_effect_ids

    def review(self, *, account: Optional[str] = None) -> Dict[str, Any]:
        scan = self.scan(account=account, enqueue_receipts=False)
        audit = self.audit(account=account)
        effects = self.list_effects(
            account=account,
            latest_only=True,
            states=UNRESOLVED_STATES,
        )
        return {
            "success": True,
            "scan": scan,
            "audit": audit,
            "effects": effects,
            "count": len(effects),
        }

    def list_effects(
        self,
        *,
        account: Optional[str] = None,
        latest_only: bool = True,
        states: Optional[set[str]] = None,
    ) -> list[Dict[str, Any]]:
        """List by every affected account, including the previous identity."""
        effects = self.store.list_effects(
            latest_only=latest_only,
            states=states,
        )
        if account:
            effects = [
                effect
                for effect in effects
                if account in self._effect_accounts(effect)
            ]
        return effects

    def _current_flow_accounts(self) -> dict[str, str]:
        if self._current_flow_accounts_cache is None:
            flows = self._load_authoritative_cash_flows()
            self._current_flow_accounts_cache = {
                self._flow_record_id(flow): self._flow_account(flow)
                for flow in flows
                if self._flow_record_id(flow)
            }
        return self._current_flow_accounts_cache

    def _defer_source_change(
        self,
        effect: Dict[str, Any],
        *,
        new_source_hash: str,
        new_source: Dict[str, Any],
    ) -> bool:
        """Keep compensation current until its recorded targets are resolved."""
        for event in reversed(self.store.list_events(effect["effect_id"])):
            if (
                event["event_type"] == "source_change_deferred_for_compensation"
                and (event.get("payload") or {}).get("new_source_hash")
                == new_source_hash
            ):
                return False
        self.store.append_event(
            effect["effect_id"],
            "source_change_deferred_for_compensation",
            {
                "old_source_hash": effect["source_hash"],
                "new_source_hash": new_source_hash,
                "new_source": new_source,
            },
        )
        return True

    def _current_cash_flow_source(
        self,
        effect: Dict[str, Any],
    ) -> tuple[Dict[str, Any], str, str, Optional[str]]:
        """Read the authoritative source and persist a correction when it moved."""
        verified_existing = self._verified_effect_source(effect)
        if effect["effect_kind"] != "cash_flow":
            return verified_existing, effect["source_hash"], effect["mode"], None
        # Never scope this read by the old account. A user may have corrected
        # the account on the same Feishu record.
        flows = self._load_authoritative_cash_flows()
        self._current_flow_accounts_cache = {
            self._flow_record_id(flow): self._flow_account(flow)
            for flow in flows
            if self._flow_record_id(flow)
        }
        current = next(
            (
                flow
                for flow in flows
                if self._flow_record_id(flow) == str(effect["record_id"])
            ),
            None,
        )
        error: Optional[str] = None
        if current is None:
            existing_source = dict(verified_existing)
            source = (
                existing_source
                if existing_source.get("deleted")
                else {
                    **existing_source,
                    "deleted": True,
                    "signed_amount": "0.00",
                    "previous_source_hash": effect["source_hash"],
                }
            )
            mode = (
                "apply"
                if effect["mode"] == "apply"
                and effect["state"] in {"applying", "applied"}
                else "record_only"
            )
            state = "pending"
            event_type = "deletion_discovered"
        else:
            try:
                source = self.source_from_cash_flow(current)
                mode = (
                    "record_only"
                    if date.fromisoformat(source["flow_date"]) < self.store.cutover_date
                    else "apply"
                )
                event_type = "source_changed"
            except Exception as exc:
                source = self._raw_source(current)
                mode = "apply"
                state = "blocked"
                error = str(exc)
                event_type = "source_changed_blocked"
            else:
                state = self._initial_state(source, mode)
        source_hash = sha256_json({
            "contract": HASH_CONTRACT_VERSION,
            "source": source,
        })
        if source_hash == effect["source_hash"]:
            return source, source_hash, mode, None
        if effect["state"] in _PROTECTED_INFLIGHT_STATES:
            self._defer_source_change(
                effect,
                new_source_hash=source_hash,
                new_source=source,
            )
            return source, source_hash, mode, None
        proof = self.audit_timestamp_proof(effect, source, mode)
        if proof is not None:
            self.store.inherit_audit_completion(parent=effect, source=source, proof=proof)
            return source, source_hash, mode, None
        correction = self.store.create_version(
            source=source,
            source_hash=source_hash,
            state=state,
            mode=mode,
            effect_kind="cash_flow",
            event_type=event_type,
        )
        if error:
            correction = self.store.update_effect(
                correction["effect_id"],
                state="blocked",
                fields={"last_error": error},
                event_type="blocked",
                event_payload={"error": error},
                expected_states={"blocked"},
            )
        self.store.append_event(
            effect["effect_id"],
            "authoritative_source_changed",
            {
                "old_source_hash": effect["source_hash"],
                "new_source_hash": source_hash,
                "correction_effect_id": correction["effect_id"],
            },
        )
        return source, source_hash, mode, correction["effect_id"]

    def observe_futu_cash(
        self,
        *,
        account: str,
        cash_by_currency: Dict[str, Any],
        account_id: Optional[int],
        profile_fingerprint: Optional[str],
        source_name: str = "futu-openapi",
    ) -> Dict[str, Any]:
        """Persist observe-only OpenD drift without changing cash_flow or holdings."""
        if account_id is None:
            raise RuntimeError("Futu observation lacks account_id evidence")
        if not profile_fingerprint:
            raise RuntimeError("Futu observation lacks profile fingerprint")
        created = resolved = suppressed = deferred = 0
        effects: list[Dict[str, Any]] = []
        with process_lock("cash-flow-effects:scanner"):
            for currency in sorted(CASH_ASSETS):
                raw = (cash_by_currency or {}).get(currency)
                if raw is None:
                    continue
                observed = self._money(raw)
                source = {
                    "record_id": (
                        "futu-reconciliation:"
                        f"{self._identity(CASH_ASSETS[currency], account, FUTU_BROKER)}"
                    ),
                    "flow_date": bj_today().isoformat(),
                    "account": account,
                    "broker": FUTU_BROKER,
                    "currency": currency,
                    "signed_amount": "0.00",
                    "observed_target": observed,
                    "account_id": int(account_id),
                    "profile_fingerprint": str(profile_fingerprint),
                    "observation_source": str(source_name),
                }
                competing = []
                for effect in self.store.list_effects(
                    latest_only=True,
                    states=UNRESOLVED_STATES,
                ):
                    if (
                        effect["effect_kind"] != "cash_flow"
                        or effect["mode"] != "apply"
                    ):
                        continue
                    if any(
                        operation_source.get("account") == account
                        and operation_source.get("broker") == FUTU_BROKER
                        and operation_source.get("currency") == currency
                        for operation_source, _ in self._cash_flow_operations(effect)
                    ):
                        competing.append(effect)
                record_id = source["record_id"]
                current_reconciliation = self.store.get_latest_for_record(
                    record_id,
                    effect_kind="broker_cash_reconciliation",
                )
                if competing:
                    if (
                        current_reconciliation
                        and current_reconciliation["state"] in UNRESOLVED_STATES
                    ):
                        if current_reconciliation["state"] in _PROTECTED_INFLIGHT_STATES:
                            if self._defer_source_change(
                                current_reconciliation,
                                new_source_hash=(
                                    f"cash_flow:{competing[-1]['effect_id']}"
                                ),
                                new_source={
                                    "cash_flow_effect_id": competing[-1]["effect_id"],
                                    "reason": "competing_cash_flow",
                                },
                            ):
                                deferred += 1
                        else:
                            self.store.update_effect(
                                current_reconciliation["effect_id"],
                                state="superseded_by_cash_flow",
                                event_type="superseded_by_cash_flow",
                                event_payload={
                                    "cash_flow_effect_id": competing[-1]["effect_id"]
                                },
                                expected_states=UNRESOLVED_STATES - _PROTECTED_INFLIGHT_STATES,
                            )
                    suppressed += 1
                    continue
                holding = self.storage.get_holding_fresh(
                    CASH_ASSETS[currency],
                    account,
                    FUTU_BROKER,
                )
                current_amount = self._money(holding.quantity if holding else 0)
                if current_amount == observed:
                    if (
                        current_reconciliation
                        and current_reconciliation["state"] in UNRESOLVED_STATES
                    ):
                        if current_reconciliation["state"] in _PROTECTED_INFLIGHT_STATES:
                            if self._defer_source_change(
                                current_reconciliation,
                                new_source_hash=f"observation_matches:{observed}",
                                new_source={
                                    "observed_target": observed,
                                    "reason": (
                                        "observation_matches_during_compensation"
                                    ),
                                },
                            ):
                                deferred += 1
                        else:
                            self.store.update_effect(
                                current_reconciliation["effect_id"],
                                state="applied",
                                event_type="resolved_by_observation",
                                event_payload={"observed_target": observed},
                                expected_states=UNRESOLVED_STATES - _PROTECTED_INFLIGHT_STATES,
                            )
                            resolved += 1
                    continue
                source["current_holding"] = current_amount
                source_hash = sha256_json({
                    "contract": HASH_CONTRACT_VERSION,
                    "source": source,
                })
                if (
                    current_reconciliation
                    and current_reconciliation["state"] in _PROTECTED_INFLIGHT_STATES
                    and current_reconciliation["source_hash"] != source_hash
                ):
                    if self._defer_source_change(
                        current_reconciliation,
                        new_source_hash=source_hash,
                        new_source=source,
                    ):
                        deferred += 1
                    effects.append(current_reconciliation)
                    continue
                if (
                    current_reconciliation
                    and current_reconciliation["state"] in _PROTECTED_INFLIGHT_STATES
                ):
                    effects.append(current_reconciliation)
                    continue
                effect = self.store.create_version(
                    source=source,
                    source_hash=source_hash,
                    state="pending",
                    mode="apply",
                    effect_kind="broker_cash_reconciliation",
                    event_type="futu_cash_drift",
                )
                if (
                    not current_reconciliation
                    or current_reconciliation["effect_id"] != effect["effect_id"]
                ):
                    created += 1
                effects.append(effect)
        return {
            "success": True,
            "account": account,
            "created": created,
            "resolved": resolved,
            "deferred_for_compensation": deferred,
            "suppressed_by_cash_flow": suppressed,
            "effects": effects,
        }

    def _fresh_holding(self, source: Dict[str, Any]) -> Optional[Holding]:
        asset_id = CASH_ASSETS[source["currency"]]
        return self.storage.get_holding_fresh(
            asset_id,
            source["account"],
            source["broker"],
        )

    @staticmethod
    def _source_identity(source: Dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(source.get("account") or ""),
            str(source.get("broker") or ""),
            str(source.get("currency") or "").upper(),
        )

    @staticmethod
    def _verified_effect_source(
        effect: Dict[str, Any],
        *,
        require_digest: bool = True,
    ) -> Dict[str, Any]:
        if (
            not require_digest
            and "source_hash" not in effect
            and "hash_contract_version" not in effect
        ):
            return dict(effect.get("source") or {})
        return verify_effect_source_digest(
            effect_id=str(effect.get("effect_id") or ""),
            hash_contract_version=str(effect.get("hash_contract_version") or ""),
            source_hash=str(effect.get("source_hash") or ""),
            source_json=effect.get("source"),
            row_columns=effect,
        )

    def _cash_flow_operations(
        self,
        effect: Dict[str, Any],
        *,
        require_digest: bool = True,
    ) -> list[tuple[Dict[str, Any], Decimal]]:
        """Return deterministic deltas for every identity touched by a version."""
        current_source = self._verified_effect_source(
            effect,
            require_digest=require_digest,
        )
        current_amount = self._decimal(current_source.get("signed_amount") or "0")
        previous = self.store.get_previous_applied(effect["effect_id"])
        if not previous:
            return [(current_source, current_amount)]

        previous_source = self._verified_effect_source(
            previous,
            require_digest=require_digest,
        )
        previous_amount = self._decimal(
            previous_source.get("signed_amount") or "0"
        )
        if self._source_identity(previous_source) == self._source_identity(
            current_source
        ):
            return [(current_source, current_amount - previous_amount)]

        operations = [
            (previous_source, -previous_amount),
            (current_source, current_amount),
        ]
        return [
            (operation_source, delta)
            for operation_source, delta in operations
            if delta != 0
        ]

    def _effect_accounts(self, effect: Dict[str, Any]) -> set[str]:
        accounts = {
            str((effect.get("source") or {}).get("account") or ""),
            str(effect.get("account") or ""),
        }
        if effect.get("effect_kind") == "cash_flow":
            previous = self.store.get_previous_applied(effect["effect_id"])
            if previous:
                accounts.add(
                    str((previous.get("source") or {}).get("account") or "")
                )
            if effect.get("state") == "compensation_pending":
                accounts.add(
                    self._current_flow_accounts().get(
                        str(effect.get("record_id") or ""),
                        "",
                    )
                )
        for target in effect.get("targets") or []:
            if isinstance(target, dict):
                accounts.add(str(target.get("account") or ""))
        return {account for account in accounts if account}

    @staticmethod
    def _is_nav_blocker(effect: Dict[str, Any], nav_date: date) -> bool:
        state = str(effect["state"])
        if state in TERMINAL_STATES or state.startswith("superseded"):
            return False
        flow_date = date.fromisoformat(str(effect["flow_date"]))
        return not (state == "scheduled" and nav_date < flow_date)

    def _blockers_for_account(
        self,
        *,
        account: str,
        nav_date: date,
    ) -> list[Dict[str, Any]]:
        return [
            effect
            for effect in self.store.list_effects(latest_only=True)
            if account in self._effect_accounts(effect)
            and self._is_nav_blocker(effect, nav_date)
        ]

    def _nav_blocker_payload(
        self,
        effect: Dict[str, Any],
        *,
        account: str,
    ) -> Dict[str, Any]:
        operations: list[Dict[str, Any]] = []
        if effect["effect_kind"] == "cash_flow":
            try:
                operations = [
                    {
                        "account": operation_source.get("account"),
                        "broker": operation_source.get("broker"),
                        "currency": operation_source.get("currency"),
                        "signed_amount": self._money(delta),
                        "flow_date": operation_source.get("flow_date"),
                    }
                    for operation_source, delta in self._cash_flow_operations(
                        effect,
                        require_digest=False,
                    )
                    if operation_source.get("account") == account
                ]
            except (TypeError, ValueError):
                operations = []
        if not operations and (
            effect["effect_kind"] != "cash_flow"
            or effect.get("account") == account
        ):
            operations = [{
                "account": effect.get("account"),
                "broker": effect.get("broker"),
                "currency": effect.get("currency"),
                "signed_amount": effect.get("signed_amount"),
                "flow_date": effect.get("flow_date"),
            }]
        unique_operation = operations[0] if len(operations) == 1 else {}
        return {
            "effect_id": effect["effect_id"],
            "effect_kind": effect["effect_kind"],
            "state": effect["state"],
            "record_id": effect["record_id"],
            "flow_date": unique_operation.get("flow_date"),
            "broker": unique_operation.get("broker"),
            "currency": unique_operation.get("currency"),
            "signed_amount": unique_operation.get("signed_amount"),
            "operations": operations,
            "last_error": effect.get("last_error"),
        }

    def _futu_target(
        self,
        source: Dict[str, Any],
        *,
        snapshot_cache: Optional[Dict[str, Any]] = None,
    ) -> tuple[str, Dict[str, Any]]:
        account = source["account"]
        snapshot = (
            snapshot_cache.get(account)
            if snapshot_cache is not None
            else None
        )
        if snapshot is None:
            provider = self.futu_provider_factory(account)
            snapshot = provider.fetch_balances()
            if snapshot_cache is not None:
                snapshot_cache[account] = snapshot
        balances = dict(snapshot.cash_by_currency or {})
        currency = source["currency"]
        if currency not in balances or balances[currency] is None:
            raise RuntimeError(
                f"Futu OpenD response lacks authoritative {currency} cash"
            )
        if snapshot.account_id is None:
            raise RuntimeError("Futu observation lacks account_id evidence")
        profile_fingerprint = snapshot.profile_fingerprint
        if not profile_fingerprint:
            raise RuntimeError("Futu observation lacks profile fingerprint")
        return self._money(balances[currency]), {
            "source": snapshot.source,
            "account_id": snapshot.account_id,
            "profile_fingerprint": profile_fingerprint,
            "cash_by_currency": {
                key: self._money(value) if value is not None else None
                for key, value in balances.items()
            },
        }

    def _target_holding(
        self,
        *,
        before: Optional[Holding],
        source: Dict[str, Any],
        target_amount: str,
    ) -> Holding:
        if before:
            target = Holding(**before.model_dump())
            target.quantity = float(target_amount)
            return target
        currency = source["currency"]
        return Holding(
            asset_id=CASH_ASSETS[currency],
            asset_name=CASH_NAMES[currency],
            asset_type=AssetType.CASH,
            account=source["account"],
            broker=source["broker"],
            quantity=float(target_amount),
            currency=currency,
            asset_class=AssetClass.CASH,
            industry="现金",
        )

    def _detect_reflection_action(
        self,
        *,
        operations: list[tuple[Dict[str, Any], Optional[Decimal]]],
        holdings_snapshot: Optional[dict[str, Optional[Any]]] = None,
    ) -> Dict[str, Any]:
        """Auto-decide whether each non-Futu cash-flow operation is already
        reflected in the fresh holding, against the confirmed fingerprint
        baseline.

        Returns {"action": "already_reflected" | "apply_delta" | None,
        "rows": [...]} so the caller can render a helpful message when the
        decision is ambiguous (e.g. a deposit followed by a concurrent trade
        moved the cash between the baseline and baseline+event).
        """
        net: dict[str, Decimal] = defaultdict(Decimal)
        for operation_source, delta in operations:
            if delta is None:
                continue
            asset_id = CASH_ASSETS.get(
                str(operation_source.get("currency") or "").upper()
            )
            if not asset_id:
                continue
            identity = self._identity(
                asset_id,
                operation_source.get("account"),
                operation_source.get("broker"),
            )
            net[identity] += self._decimal(delta)
        if not net:
            return {"action": None, "rows": []}
        fingerprints = {
            row["holding_identity"]: row
            for row in self.store.list_fingerprints(account=None)
        }
        decisions: list[str] = []
        rows: list[Dict[str, Any]] = []
        all_have_baseline = True
        for identity, delta in net.items():
            asset_id, account, broker = identity.split("|", 2)
            if holdings_snapshot is not None:
                holding = holdings_snapshot.get(identity)
            else:
                holding = self.storage.get_holding_fresh(asset_id, account, broker)
            current = self._money(holding.quantity if holding else 0)
            # Prefer the baseline recorded by a non-Futu manual holding
            # auto-accept (cash_holding_external_change). Its source preserves
            # the pre-change amount even after the fingerprint baseline was
            # reset to the current (post-edit) value, which happens when the
            # operator updated holdings before logging the cash flow. Falling
            # back to the live fingerprint keeps the plain "deposit not yet
            # reflected" case working.
            external = self.store.get_latest_for_record(
                f"holding:{identity}",
                effect_kind="cash_holding_external_change",
            )
            external_baseline = None
            if external is not None:
                external_source = self._verified_effect_source(external)
                if (
                    external_source.get("holding_identity") is not None
                    and external_source.get("holding_identity") != identity
                ):
                    raise ValueError(
                        f"cash_holding_external_change holding_identity mismatch for "
                        f"effect_id={external.get('effect_id')}: "
                        f"expected={identity!r}, source={external_source.get('holding_identity')!r}"
                    )
                external_baseline = external_source.get("last_confirmed_amount")
            baseline = (
                external_baseline
                if external_baseline is not None
                else (
                    (fingerprints.get(identity) or {}).get(
                        "last_confirmed_amount"
                    )
                )
            )
            rows.append({
                "broker": broker,
                "currency": asset_id.split("-", 1)[0],
                "current": current,
                "baseline": (
                    baseline if baseline is not None else "unset"
                ),
                "expected": (
                    self._money(self._decimal(baseline) + delta)
                    if baseline is not None
                    else None
                ),
                "delta": self._money(delta),
            })
            if baseline is None:
                all_have_baseline = False
                continue
            if current == self._money(self._decimal(baseline) + delta):
                decisions.append("already_reflected")
            elif current == self._money(baseline):
                decisions.append("apply_delta")
        if not all_have_baseline or not decisions:
            return {"action": None, "rows": rows}
        action = (
            decisions[0]
            if all(decision == decisions[0] for decision in decisions)
            else None
        )
        return {"action": action, "rows": rows}

    def _sqlite_futu_posting_owner(
        self,
        *,
        account: str,
        reference: str,
    ) -> Optional[str]:
        if getattr(self.storage, "backend_name", None) != "sqlite":
            return None
        conn_mgr = getattr(self.storage, "connection_manager", None)
        if conn_mgr is None:
            return None
        with conn_mgr.read_connection() as conn:
            row = conn.execute(
                """
                SELECT effect_id FROM effect_apply_receipts
                WHERE futu_posting_account = ? AND futu_posting_reference = ?
                """,
                (account, reference),
            ).fetchone()
        return str(row["effect_id"]) if row is not None else None

    @staticmethod
    def _normalize_futu_posting_input(
        posting: Optional[Dict[str, str]],
    ) -> tuple[str, datetime]:
        if (
            not isinstance(posting, dict)
            or not str(posting.get("reference") or "").strip()
            or not str(posting.get("posted_at") or "").strip()
        ):
            raise ValueError("Futu cash flow requires its broker posting reference and timestamp")
        raw_posted_at = str(posting["posted_at"]).strip()
        posted = datetime.fromisoformat(raw_posted_at)
        if posted.tzinfo is None:
            raise ValueError("Futu cash posting timestamp requires a timezone")
        return str(posting["reference"]).strip(), posted

    def _futu_cash_posting(
        self,
        source: Dict[str, Any],
        posting: Optional[Dict[str, str]],
        *,
        effect_id: Optional[str] = None,
    ) -> dict:
        reference, posted = self._normalize_futu_posting_input(posting)
        sync = FutuSyncEvidenceStore().cash_write(source["account"])
        if (
            not sync or sync.get("status") != "verified"
            or not sync.get("cash_read_started_at")
            or datetime.fromisoformat(sync["cash_read_started_at"]) <= posted
        ):
            raise ValueError("Futu cash flow requires a verified cash sync after the broker posting")
        for effect in self.store.list_effects(
            latest_only=False,
            states=set(_FUTU_POSTING_CLAIMED_STATES),
        ):
            prior = (effect.get("confirmation") or {}).get("futu_posting") or {}
            prior_account = str(prior.get("account") or effect.get("account") or "")
            if prior_account != source["account"] or prior.get("reference") != reference:
                continue
            if prior.get("record_id") != source["record_id"]:
                raise CashFlowEffectConflictError(
                    "Futu posting is already assigned to another cash flow",
                    code="FUTU_POSTING_ALREADY_CLAIMED",
                    status_code=409,
                    details={
                        "account": source["account"],
                        "reference": reference,
                        "claimed_by_effect_id": effect.get("effect_id"),
                        "claimed_by_record_id": prior.get("record_id"),
                        "claimed_state": effect.get("state"),
                    },
                )
            if (
                effect_id is not None
                and str(effect.get("effect_id") or "") != str(effect_id)
                and (
                    str(prior.get("signed_amount") or "") != str(source.get("signed_amount") or "")
                    or str(prior.get("currency") or "").upper() != str(source.get("currency") or "").upper()
                )
            ):
                raise CashFlowEffectConflictError(
                    "Futu posting is already claimed by another effect version of this cash flow",
                    code="FUTU_POSTING_ALREADY_CLAIMED",
                    status_code=409,
                    details={
                        "account": source["account"],
                        "reference": reference,
                        "claimed_by_effect_id": effect.get("effect_id"),
                        "claimed_by_record_id": prior.get("record_id"),
                        "claimed_state": effect.get("state"),
                    },
                )
        sqlite_owner = self._sqlite_futu_posting_owner(
            account=source["account"],
            reference=reference,
        )
        if sqlite_owner is not None and (
            effect_id is None or str(sqlite_owner) != str(effect_id)
        ):
            raise CashFlowEffectConflictError(
                "Futu posting is already claimed by another effect in SQLite receipts",
                code="FUTU_POSTING_ALREADY_CLAIMED",
                status_code=409,
                details={
                    "account": source["account"],
                    "reference": reference,
                    "claimed_by_effect_id": sqlite_owner,
                },
            )
        return {
            "reference": reference, "posted_at": posted.isoformat(),
            "account": source["account"], "record_id": source["record_id"],
            "currency": source["currency"], "signed_amount": source["signed_amount"],
            "snapshot_id": sync["snapshot_id"], "cash_read_started_at": sync["cash_read_started_at"],
        }

    def _sqlite_account_holding_brokers(self, account_id: str) -> list[str]:
        if getattr(self.storage, "backend_name", None) != "sqlite":
            return []
        conn_mgr = getattr(self.storage, "connection_manager", None)
        if conn_mgr is None:
            return []
        with conn_mgr.read_connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT broker FROM holdings WHERE account = ?",
                (account_id,),
            ).fetchall()
        return [str(r["broker"]) for r in rows if r["broker"] and str(r["broker"]).strip()]

    def _build_sqlite_preconditions(
        self,
        target_rows: list[Dict[str, Any]],
    ) -> list[Dict[str, Any]]:
        preconditions: list[Dict[str, Any]] = []
        for row in target_rows:
            ident = row["identity"]
            live = self.storage.holdings.find_holding_decimal_row(
                account=str(ident["account"]),
                broker=str(ident["broker"]),
                asset_id=str(ident["asset_id"]),
            )
            if live is not None:
                preconditions.append({
                    "exists": True,
                    "record_id": str(live["record_id"]),
                    "row_version": int(live["row_version"]),
                })
            else:
                preconditions.append({
                    "exists": False,
                    "record_id": None,
                    "row_version": None,
                })
        return preconditions

    def _build_preview(
        self,
        effect: Dict[str, Any],
        *,
        external_action: Optional[str] = None,
        historical_apply: bool = False,
        futu_posting: Optional[Dict[str, str]] = None,
        require_explicit_manual_action: bool = False,
    ) -> Dict[str, Any]:
        if effect["state"] == "scheduled":
            raise ValueError("scheduled effect cannot be previewed")
        if effect["state"] in _PROTECTED_INFLIGHT_STATES:
            raise CashFlowEffectConflictError(
                f"effect cannot be previewed from state={effect['state']}",
                code="EFFECT_APPLYING_IN_PROGRESS",
                status_code=409,
                details={"effect_id": effect["effect_id"], "state": effect["state"]},
            )
        if effect["state"] not in {"pending", "blocked", "previewed", "stale"}:
            raise ValueError(f"effect cannot be previewed from state={effect['state']}")
        source = self._verified_effect_source(effect)
        is_sqlite = getattr(self.storage, "backend_name", None) == "sqlite"
        if is_sqlite and effect["effect_kind"] != "cash_flow":
            if effect["effect_kind"] == "broker_cash_reconciliation":
                raise CashFlowEffectConflictError(
                    "SQLite backend forbids balance-mutating broker_cash_reconciliation; "
                    "use FutuBalanceSyncService",
                    code="UNSUPPORTED_NON_CASH_FLOW_BALANCE_MUTATION",
                    status_code=409,
                    details={
                        "effect_id": effect["effect_id"],
                        "effect_kind": effect["effect_kind"],
                    },
                )
            if effect["effect_kind"] == "cash_holding_external_change":
                src_broker_id = normalize_broker_identity(source.get("broker"))
                if src_broker_id.scope == "futu" or external_action != "accept_current":
                    raise CashFlowEffectConflictError(
                        "SQLite backend only allows zero-write external_action='accept_current' "
                        "for cash_holding_external_change; use ManualHoldingService for balance edits",
                        code="UNSUPPORTED_NON_CASH_FLOW_BALANCE_MUTATION",
                        status_code=409,
                        details={
                            "effect_id": effect["effect_id"],
                            "effect_kind": effect["effect_kind"],
                            "external_action": external_action,
                        },
                    )
        futu_sync = FutuSyncEvidenceStore()
        futu_proof = None
        is_compound_cross_broker = False
        if effect["effect_kind"] == "cash_flow":
            if external_action is not None and external_action not in {
                "apply_delta",
                "already_reflected",
            }:
                raise ValueError(
                    f"invalid external_action={external_action!r}; "
                    "expected 'apply_delta' or 'already_reflected'"
                )
            all_operations = self._cash_flow_operations(effect)
            futu_ops: list[tuple[Dict[str, Any], Decimal]] = []
            manual_ops: list[tuple[Dict[str, Any], Decimal]] = []
            for operation, delta in all_operations:
                broker_identity = normalize_broker_identity(operation.get("broker"))
                op_account = str(operation.get("account") or "")
                op_manages_cash = bool(futu_sync.manages_cash(op_account))
                if broker_identity.scope == "unknown":
                    raise BrokerPolicyError(
                        f"cash-flow leg uses invalid or unknown broker identity: {operation.get('broker')!r}",
                        code="INVALID_BROKER_IDENTITY",
                        status_code=422,
                        details={
                            "effect_id": effect["effect_id"],
                            "account": op_account,
                            "broker": operation.get("broker"),
                        },
                    )
                if broker_identity.scope == "futu":
                    if op_manages_cash:
                        if broker_identity.trimmed != FUTU_BROKER:
                            raise BrokerPolicyError(
                                f"managed Futu cash-flow leg must use canonical broker {FUTU_BROKER!r}, "
                                f"got {broker_identity.trimmed!r}",
                                code="NON_CANONICAL_FUTU_BROKER",
                                status_code=422,
                                details={
                                    "effect_id": effect["effect_id"],
                                    "account": op_account,
                                    "broker": broker_identity.trimmed,
                                    "expected_broker": FUTU_BROKER,
                                },
                            )
                        futu_ops.append((operation, delta))
                    else:
                        if broker_identity.trimmed != FUTU_BROKER or is_sqlite:
                            raise BrokerPolicyError(
                                f"unmanaged account {op_account!r} cannot execute cash-flow leg "
                                f"with Futu broker/alias {broker_identity.trimmed!r}",
                                code="AMBIGUOUS_FUTU_BROKER_ALIAS",
                                status_code=409,
                                details={
                                    "effect_id": effect["effect_id"],
                                    "account": op_account,
                                    "broker": broker_identity.trimmed,
                                },
                            )
                        manual_ops.append((operation, delta))
                else:
                    if is_sqlite:
                        existing_holding_brokers = self._sqlite_account_holding_brokers(op_account)
                        broker_conflicts = find_account_broker_conflicts(
                            broker_identity,
                            existing_holding_brokers,
                        )
                        if broker_conflicts:
                            raise BrokerPolicyError(
                                f"cash-flow leg broker {broker_identity.trimmed!r} conflicts with existing "
                                f"holding broker(s) in account {op_account!r}: "
                                + ", ".join(item["existing_broker"] for item in broker_conflicts),
                                code="AMBIGUOUS_BROKER_NAME",
                                status_code=409,
                                details={
                                    "effect_id": effect["effect_id"],
                                    "account": op_account,
                                    "broker": broker_identity.trimmed,
                                    "conflicts": broker_conflicts,
                                },
                            )
                    manual_ops.append((operation, delta))
            if len(futu_ops) > 1:
                raise CashFlowEffectConflictError(
                    "cash-flow correction spans multiple managed Futu legs and requires manual intervention",
                    code="EFFECT_MANUAL_INTERVENTION_REQUIRED",
                    status_code=409,
                    details={"effect_id": effect["effect_id"], "futu_leg_count": len(futu_ops)},
                )
            if futu_ops:
                futu_op_source, futu_delta = futu_ops[0]
                posting_source = {
                    **futu_op_source,
                    "record_id": source["record_id"],
                    "signed_amount": self._money(futu_delta),
                }
                if source.get("deleted"):
                    if futu_posting is not None:
                        raise ValueError("deleted Futu cash-flow effect does not accept futu_posting")
                    futu_proof = {
                        "deleted": True,
                        "record_id": source["record_id"],
                        "account": futu_op_source["account"],
                    }
                else:
                    futu_proof = self._futu_cash_posting(
                        posting_source,
                        futu_posting,
                        effect_id=effect["effect_id"],
                    )
            elif futu_posting is not None:
                raise ValueError("non-Futu cash-flow effect does not accept futu_posting")
            if futu_ops and manual_ops:
                is_compound_cross_broker = True
                if external_action not in {"apply_delta", "already_reflected"}:
                    raise ValueError(
                        "cross-broker Futu/manual correction requires explicit "
                        "external_action='apply_delta' or 'already_reflected' alongside futu_posting"
                    )
            if futu_ops and not manual_ops and external_action is not None:
                raise ValueError(
                    "pure managed Futu cash-flow effect does not accept external_action; "
                    "provide futu_posting only"
                )
            operations = manual_ops
        else:
            if futu_posting is not None:
                raise ValueError(f"{effect['effect_kind']} effect does not accept futu_posting")
            src_broker_identity = normalize_broker_identity(source.get("broker"))
            managed_futu = (
                src_broker_identity.scope == "futu"
                and bool(futu_sync.manages_cash(source["account"]))
            )
            if managed_futu:
                raise ValueError("refresh the Futu account to reconcile its cash")
            if src_broker_identity.scope == "futu" and src_broker_identity.trimmed != FUTU_BROKER:
                raise BrokerPolicyError(
                    f"non-canonical Futu broker alias cannot be executed manually: {src_broker_identity.trimmed!r}",
                    code="AMBIGUOUS_FUTU_BROKER_ALIAS",
                    status_code=409,
                    details={"effect_id": effect["effect_id"], "broker": src_broker_identity.trimmed},
                )
            operations = [(source, None)]
        if futu_proof and not operations:
            payload = {
                "hash_contract_version": HASH_CONTRACT_VERSION,
                "effect_id": effect["effect_id"], "version": effect["version"],
                "source_hash": effect["source_hash"], "mode": "record_only",
                "futu_posting": futu_proof, "targets": [],
            }
            return {
                "effect_id": effect["effect_id"], "mode": "record_only",
                "before": None, "targets": [], "warnings": [],
                "target_source": "futu_posting_record_only",
                "preview_hash": sha256_json(payload), "hash_payload": payload,
                "futu_posting": futu_proof,
            }
        if effect["mode"] == "record_only" and not historical_apply:
            payload = {
                "hash_contract_version": HASH_CONTRACT_VERSION,
                "effect_id": effect["effect_id"],
                "version": effect["version"],
                "source_hash": effect["source_hash"],
                "mode": "record_only",
                "targets": [],
                **({"external_action": external_action} if external_action is not None else {}),
                **({"futu_posting": futu_proof} if futu_proof else {}),
            }
            return {
                "effect_id": effect["effect_id"],
                "mode": "record_only",
                **({"external_action": external_action} if external_action is not None else {}),
                "before": None,
                "targets": [],
                "target_source": "record_only",
                "warnings": [],
                **({"futu_posting": futu_proof} if futu_proof else {}),
                **({"compound_cross_broker": True} if is_compound_cross_broker else {}),
                "preview_hash": sha256_json(payload),
                "hash_payload": payload,
            }

        warnings: list[str] = []
        snapshot_cache: Dict[str, Any] = {}
        operation_holdings: dict[str, Optional[Holding]] = {}
        if effect["effect_kind"] == "cash_flow":
            # Fetch the fresh holding once per involved identity and share it
            # between reflection detection and target building.
            for operation_source, _ in operations:
                currency = str(operation_source.get("currency") or "").upper()
                if currency not in CASH_ASSETS:
                    continue
                identity = self._identity(
                    CASH_ASSETS[currency],
                    operation_source.get("account"),
                    operation_source.get("broker"),
                )
                if identity not in operation_holdings:
                    operation_holdings[identity] = self._fresh_holding(
                        operation_source
                    )
            if any(
                operation_source.get("broker") != FUTU_BROKER
                for operation_source, _ in operations
            ) and external_action not in {"apply_delta", "already_reflected"}:
                if require_explicit_manual_action:
                    raise ValueError(
                        "non-Futu cash-flow effect requires explicit "
                        "external_action='apply_delta' or 'already_reflected'"
                    )
                detection = self._detect_reflection_action(
                    operations=operations,
                    holdings_snapshot=operation_holdings,
                )
                if detection["action"] is None:
                    detail = "; ".join(
                        f"{row['broker']}/{row['currency']} "
                        f"current={row['current']} "
                        f"baseline={row['baseline']} "
                        f"baseline+event={row['expected']}"
                        for row in detection["rows"]
                    )
                    raise ValueError(
                        "ambiguous cash-flow reflection (current matches neither "
                        f"baseline nor baseline+event): {detail}; specify "
                        "external_action=apply_delta or already_reflected"
                    )
                external_action = detection["action"]
                warnings.append(
                    f"auto-detected external_action={external_action}"
                )
        target_rows: list[Dict[str, Any]] = []
        for operation_source, delta in sorted(
            operations,
            key=lambda item: self._source_identity(item[0]),
        ):
            currency = str(operation_source.get("currency") or "").upper()
            if currency not in CASH_ASSETS:
                raise ValueError(f"unsupported target currency: {currency}")
            if not operation_source.get("account"):
                raise ValueError("target account is required")
            if not operation_source.get("broker"):
                raise ValueError("target broker is required")

            if operation_holdings:
                identity = self._identity(
                    CASH_ASSETS[currency],
                    operation_source["account"],
                    operation_source["broker"],
                )
                before = operation_holdings.get(identity)
                if before is None:
                    before = self._fresh_holding(operation_source)
            else:
                before = self._fresh_holding(operation_source)
            before_payload = self._holding_payload(before)
            if (
                is_sqlite
                and hasattr(self.storage, "holdings")
                and hasattr(self.storage.holdings, "find_holding_decimal_row")
            ):
                dec_row = self.storage.holdings.find_holding_decimal_row(
                    account=operation_source["account"],
                    broker=operation_source["broker"],
                    asset_id=CASH_ASSETS[currency],
                )
                if dec_row is not None:
                    before_payload["quantity"] = self._money(Decimal(str(dec_row["quantity"])))
            evidence: Optional[Dict[str, Any]] = None

            if effect["effect_kind"] == "broker_cash_reconciliation":
                target_amount, evidence = self._futu_target(
                    operation_source,
                    snapshot_cache=snapshot_cache,
                )
                row_target_source = "futu_opend_currency_cash"
            elif effect["effect_kind"] == "cash_holding_external_change":
                if operation_source["broker"] == FUTU_BROKER:
                    target_amount, evidence = self._futu_target(
                        operation_source,
                        snapshot_cache=snapshot_cache,
                    )
                    row_target_source = "futu_opend_currency_cash"
                elif external_action == "accept_current":
                    payload = {
                        "hash_contract_version": HASH_CONTRACT_VERSION,
                        "effect_id": effect["effect_id"],
                        "version": effect["version"],
                        "source_hash": effect["source_hash"],
                        "mode": "record_only",
                        "external_action": external_action,
                        "before": before_payload,
                        "befores": [before_payload],
                        "targets": [],
                    }
                    return {
                        "effect_id": effect["effect_id"],
                        "mode": "record_only",
                        "external_action": external_action,
                        "before": before_payload,
                        "befores": [before_payload],
                        "targets": [],
                        "target_source": "accepted_external_baseline",
                        "target_sources": [],
                        "warnings": [],
                        "preview_hash": sha256_json(payload),
                        "hash_payload": payload,
                    }
                elif external_action == "restore":
                    if source.get("last_confirmed_amount") is None:
                        raise ValueError(
                            "external CASH change has no confirmed baseline to restore"
                        )
                    target_amount = self._money(source["last_confirmed_amount"])
                    row_target_source = "last_confirmed_baseline"
                else:
                    raise ValueError(
                        "non-Futu external CASH change requires "
                        "external_action=accept_current or restore"
                    )
            elif operation_source["broker"] == FUTU_BROKER:
                if futu_sync.manages_cash(operation_source["account"]):
                    raise ValueError("Futu aggregate cash is owned by broker synchronization")
                target_amount, evidence = self._futu_target(
                    operation_source,
                    snapshot_cache=snapshot_cache,
                )
                expected = self._decimal(before_payload["quantity"]) + (
                    delta or Decimal("0")
                )
                variance = self._decimal(target_amount) - expected
                if variance != 0:
                    warnings.append(
                        "Futu OpenD absolute cash differs from fresh holding plus "
                        f"event for {self._source_identity(operation_source)}: "
                        f"variance={self._money(variance)}"
                    )
                row_target_source = "futu_opend_currency_cash"
            elif (
                effect["effect_kind"] == "cash_flow"
                and external_action == "already_reflected"
            ):
                target_amount = self._money(before_payload["quantity"])
                row_target_source = "manual_current_includes_event"
                warnings.append(
                    "operator declared that the fresh non-Futu holding already "
                    f"includes the event for {self._source_identity(operation_source)}"
                )
            else:
                target_decimal = self._decimal(before_payload["quantity"]) + (
                    delta or Decimal("0")
                )
                if target_decimal < 0:
                    raise ValueError(
                        "estimated non-Futu cash target cannot be negative for "
                        f"{self._source_identity(operation_source)}: "
                        f"{self._money(target_decimal)}"
                    )
                target_amount = self._money(target_decimal)
                row_target_source = "estimated_current_plus_event"
                warnings.append(
                    "target is estimated from fresh holding plus event for "
                    f"{self._source_identity(operation_source)}"
                )

            validated_target_dec = validate_holding_quantity(
                self._decimal(target_amount),
                is_cash_like=True,
                field_name="quantity",
            )
            target_amount = self._money(validated_target_dec)
            target_holding = self._target_holding(
                before=before,
                source=operation_source,
                target_amount=target_amount,
            )
            target_payload = CompensationService.serialize_holding(target_holding)
            if target_payload is None:
                raise RuntimeError("target holding serialization returned no target")
            target_rows.append({
                "identity": self._identity_payload(
                    target_holding.asset_id,
                    target_holding.account,
                    target_holding.broker,
                ),
                "before": before_payload,
                "target": target_payload,
                "target_quantity": target_amount,
                "delta": self._money(delta or 0),
                "target_source": row_target_source,
                "futu_evidence": evidence,
            })

        if not target_rows:
            raise RuntimeError("apply effect produced no holding targets")
        target_sources = [row["target_source"] for row in target_rows]
        target_source = (
            target_sources[0]
            if len(set(target_sources)) == 1
            else "mixed"
        )
        befores = [row["before"] for row in target_rows]
        targets = [row["target"] for row in target_rows]
        evidence_rows = [
            {
                "identity": row["identity"],
                "evidence": row["futu_evidence"],
            }
            for row in target_rows
            if row["futu_evidence"] is not None
        ]
        futu_evidence: Any = (
            evidence_rows[0]["evidence"]
            if len(evidence_rows) == 1
            else evidence_rows or None
        )
        sqlite_preconditions: Optional[list[Dict[str, Any]]] = None
        if is_sqlite and effect["effect_kind"] == "cash_flow":
            sqlite_preconditions = self._build_sqlite_preconditions(target_rows)
        payload = {
            "hash_contract_version": HASH_CONTRACT_VERSION,
            "effect_id": effect["effect_id"],
            "version": effect["version"],
            "source_hash": effect["source_hash"],
            "mode": "apply",
            "historical_apply": bool(historical_apply),
            "external_action": external_action,
            "before": befores[0],
            "befores": befores,
            "targets": targets,
            "target_source": target_source,
            "target_rows": target_rows,
            **({"futu_posting": futu_proof} if futu_proof else {}),
            **(
                {
                    "storage_backend": "sqlite",
                    "sqlite_preconditions": sqlite_preconditions,
                }
                if sqlite_preconditions is not None
                else {}
            ),
        }
        return {
            "effect_id": effect["effect_id"],
            "mode": "apply",
            "external_action": external_action,
            "before": befores[0],
            "befores": befores,
            "targets": targets,
            "target_source": target_source,
            "target_sources": target_sources,
            "target_rows": target_rows,
            "warnings": warnings,
            "futu_evidence": futu_evidence,
            **({"futu_posting": futu_proof} if futu_proof else {}),
            **(
                {
                    "storage_backend": "sqlite",
                    "sqlite_preconditions": sqlite_preconditions,
                }
                if sqlite_preconditions is not None
                else {}
            ),
            **({"compound_cross_broker": True} if is_compound_cross_broker else {}),
            "preview_hash": sha256_json(payload),
            "hash_payload": payload,
        }

    def preview(
        self,
        effect_id: str,
        *,
        external_action: Optional[str] = None,
        historical_apply: bool = False,
        futu_posting: Optional[Dict[str, str]] = None,
        require_explicit_manual_action: bool = False,
    ) -> Dict[str, Any]:
        self._nav_history_cache.clear()
        effect = self.store.get_effect(effect_id)
        if not effect:
            raise KeyError(f"cash-flow effect not found: {effect_id}")
        # Check state BEFORE syncing authoritative source so applying / compensation_pending
        # effects fail fast with strictly zero write side effects.
        if effect["state"] in _PROTECTED_INFLIGHT_STATES:
            raise CashFlowEffectConflictError(
                f"effect cannot be previewed from state={effect['state']}",
                code="EFFECT_APPLYING_IN_PROGRESS",
                status_code=409,
                details={"effect_id": effect_id, "state": effect["state"]},
            )
        if effect["state"] not in {"pending", "blocked", "previewed", "stale"}:
            raise ValueError(f"effect cannot be previewed from state={effect['state']}")
        latest = self.store.get_latest_for_record(
            effect["record_id"],
            effect_kind=effect["effect_kind"],
        )
        if not latest or latest["effect_id"] != effect_id:
            raise ValueError("only the latest effect version can be previewed")
        _, _, _, correction_id = self._current_cash_flow_source(effect)
        if correction_id:
            raise ValueError(
                "cash_flow source changed; use latest correction effect: "
                f"{correction_id}"
            )
        try:
            preview = self._build_preview(
                effect,
                external_action=external_action,
                historical_apply=historical_apply,
                futu_posting=futu_posting,
                require_explicit_manual_action=require_explicit_manual_action,
            )
        except Exception as exc:
            if effect["state"] in {"pending", "previewed", "stale", "blocked"}:
                self.store.update_effect(
                    effect_id,
                    state="blocked",
                    fields={"last_error": str(exc)},
                    event_type="preview_blocked",
                    event_payload={"error": str(exc)},
                    expected_states={"pending", "previewed", "stale", "blocked"},
                )
            raise
        self.store.update_effect(
            effect_id,
            state="previewed",
            fields={
                "target_source": preview["target_source"],
                "before_json": preview.get("befores") or preview["before"],
                "targets_json": preview["targets"],
                "preview_hash": preview["preview_hash"],
                "warnings_json": preview["warnings"],
                "last_error": None,
            },
            event_type="previewed",
            event_payload={
                "preview_hash": preview["preview_hash"],
                "external_action": external_action,
                "historical_apply": historical_apply,
            },
            expected_states={"pending", "blocked", "previewed", "stale"},
        )
        return preview

    def _quiesce_data_dir(self):
        conn_mgr = getattr(self.storage, "connection_manager", None)
        if conn_mgr is not None and hasattr(conn_mgr, "quiesce_data_dir"):
            return conn_mgr.quiesce_data_dir
        quiesce_fn = getattr(self.store, "_quiesce_data_dir", None)
        if callable(quiesce_fn):
            return quiesce_fn()
        return None

    @classmethod
    def _terminal_confirm_matches(
        cls,
        effect: Dict[str, Any],
        *,
        preview_hash: str,
        external_action: Optional[str],
        historical_apply: bool = False,
        futu_posting: Optional[Dict[str, str]],
        require_explicit_manual_action: bool = False,
    ) -> bool:
        stored_hash = str(effect.get("preview_hash") or "")
        if not stored_hash or stored_hash != str(preview_hash or ""):
            return False
        conf = effect.get("confirmation") or {}
        stored_exec_action = conf.get("external_action")
        req_action = external_action if external_action is not None else None
        if "requested_external_action" in conf:
            stored_req_action = conf.get("requested_external_action")
            if require_explicit_manual_action and stored_exec_action is not None and req_action is None:
                return False
            if req_action != stored_req_action:
                return False
        else:
            if req_action != stored_exec_action:
                warnings = effect.get("warnings") or ()
                was_auto_detected = (
                    not require_explicit_manual_action
                    and req_action is None
                    and stored_exec_action is not None
                    and f"auto-detected external_action={stored_exec_action}" in warnings
                )
                if not was_auto_detected:
                    return False
        stored_historical = bool(conf.get("historical_apply", False))
        if stored_historical != bool(historical_apply):
            return False
        stored_posting = conf.get("futu_posting")
        if stored_posting and not stored_posting.get("deleted"):
            try:
                req_ref, req_posted = cls._normalize_futu_posting_input(futu_posting)
            except ValueError:
                return False
            if req_ref != str(stored_posting.get("reference") or ""):
                return False
            if req_posted.isoformat() != str(stored_posting.get("posted_at") or ""):
                return False
        elif futu_posting is not None:
            return False
        return True

    def confirm(
        self,
        effect_id: str,
        *,
        preview_hash: str,
        confirm: bool,
        external_action: Optional[str] = None,
        historical_apply: bool = False,
        run_id: Optional[str] = None,
        futu_posting: Optional[Dict[str, str]] = None,
        require_explicit_manual_action: bool = False,
    ) -> Dict[str, Any]:
        if not confirm:
            raise ValueError("cash-flow effect write requires confirm=True")
        q_dir = self._quiesce_data_dir()
        with host_quiesce_shared(data_dir=q_dir), process_lock("cash-flow-effects:scanner", data_dir=q_dir):
            initial = self.store.get_effect(effect_id)
            if not initial:
                raise KeyError(f"cash-flow effect not found: {effect_id}")
            locked_accounts = sorted(self._effect_accounts(initial))
            with ExitStack() as lock_stack:
                for account in locked_accounts:
                    lock_stack.enter_context(process_lock(account_lock_key(account), data_dir=q_dir))
                lock_stack.enter_context(
                    process_lock(f"cash-flow-effect:{effect_id}", data_dir=q_dir)
                )
                return self._confirm_under_locks(
                    effect_id=effect_id,
                    preview_hash=preview_hash,
                    external_action=external_action,
                    historical_apply=historical_apply,
                    run_id=run_id,
                    locked_accounts=set(locked_accounts),
                    futu_posting=futu_posting,
                    require_explicit_manual_action=require_explicit_manual_action,
                )

    def _confirm_under_locks(
        self,
        *,
        effect_id: str,
        preview_hash: str,
        external_action: Optional[str],
        historical_apply: bool,
        run_id: Optional[str],
        locked_accounts: set[str],
        futu_posting: Optional[Dict[str, str]] = None,
        require_explicit_manual_action: bool = False,
    ) -> Dict[str, Any]:
        effect = self.store.get_effect(effect_id)
        if not effect:
            raise KeyError(f"cash-flow effect not found: {effect_id}")
        # Check state FIRST before touching source or writing anything:
        # 1. Terminal idempotent replay / mismatch rejection
        if effect["state"] in {"applied", "record_only"}:
            if self._terminal_confirm_matches(
                effect,
                preview_hash=preview_hash,
                external_action=external_action,
                historical_apply=historical_apply,
                futu_posting=futu_posting,
                require_explicit_manual_action=require_explicit_manual_action,
            ):
                return {
                    "success": True,
                    "effect": effect,
                    "already_applied": True,
                    "idempotent_replay": True,
                }
            raise CashFlowEffectConflictError(
                f"effect {effect_id} is already finalized in state={effect['state']} "
                "with different preview_hash or confirmation parameters",
                code="EFFECT_ALREADY_FINALIZED",
                status_code=409,
                details={
                    "effect_id": effect_id,
                    "state": effect["state"],
                    "stored_preview_hash": effect.get("preview_hash"),
                },
            )
        # 2. Protected in-flight states fail closed with zero writes
        if effect["state"] in _PROTECTED_INFLIGHT_STATES:
            raise CashFlowEffectConflictError(
                f"effect {effect_id} is in state={effect['state']}; recover before confirming",
                code="EFFECT_APPLYING_IN_PROGRESS",
                status_code=409,
                details={"effect_id": effect_id, "state": effect["state"]},
            )
        latest = self.store.get_latest_for_record(
            effect["record_id"],
            effect_kind=effect["effect_kind"],
        )
        if not latest or latest["effect_id"] != effect_id:
            raise ValueError("only the latest effect version can be confirmed")
        _, _, _, correction_id = self._current_cash_flow_source(effect)
        if correction_id:
            raise ValueError(
                "cash_flow source changed; use latest correction effect: "
                f"{correction_id}"
            )
        recomputed = self._build_preview(
            effect,
            external_action=external_action,
            historical_apply=historical_apply,
            futu_posting=futu_posting,
            require_explicit_manual_action=require_explicit_manual_action,
        )
        if recomputed["preview_hash"] != preview_hash:
            self.store.update_effect(
                effect_id,
                state="stale",
                event_type="preview_invalidated",
                event_payload={
                    "provided": preview_hash,
                    "current": recomputed["preview_hash"],
                },
                expected_states={"previewed", "pending", "blocked", "stale"},
            )
            self.store.enqueue_receipt(
                receipt_key=(
                    f"effect:{effect_id}:stale:"
                    f"{sha256_json({'provided': preview_hash, 'current': recomputed['preview_hash']})}"
                ),
                receipt_type="stale",
                effect_id=effect_id,
                payload={
                    "effect_id": effect_id,
                    "account": effect["account"],
                    "state": "stale",
                    "provided_preview_hash": preview_hash,
                    "current_preview_hash": recomputed["preview_hash"],
                },
            )
            raise ValueError("preview hash is stale; review and confirm again")
        if effect["state"] == "previewed" and str(effect.get("preview_hash") or "") != preview_hash:
            raise ValueError("preview hash is stale; review and confirm again")

        verified_source = self._verified_effect_source(effect)
        if effect["effect_kind"] == "cash_flow" and (
            recomputed["mode"] == "apply"
            or (recomputed.get("futu_posting") and effect["mode"] == "apply")
        ):
            account = effect["account"]
            self._nav_history_cache.pop(account, None)
            flow_date = date.fromisoformat(verified_source["flow_date"])
            if not self._previous_nav_is_final(account, flow_date):
                raise ValueError("preceding final NAV is required before cash-flow application")

        confirmation = self._operator_context(run_id)
        confirmation["preview_hash"] = preview_hash
        confirmation["external_action"] = recomputed.get("external_action")
        confirmation["requested_external_action"] = external_action
        confirmation["historical_apply"] = bool(historical_apply)
        account = effect["account"]
        if recomputed.get("futu_posting"):
            confirmation["futu_posting"] = recomputed["futu_posting"]
        if recomputed.get("storage_backend") == "sqlite" and recomputed.get("sqlite_preconditions") is not None:
            confirmation["storage_backend"] = "sqlite"
            confirmation["sqlite_preconditions"] = list(recomputed["sqlite_preconditions"])
        if recomputed["mode"] == "record_only":
            result = self.store.update_effect(
                effect_id,
                state="record_only",
                fields={"confirmation_json": confirmation},
                event_type="record_only_confirmed",
                event_payload={"preview_hash": preview_hash},
                expected_states={"previewed"},
                expected_preview_hash=preview_hash,
            )
            if effect["effect_kind"] == "cash_holding_external_change":
                source = verified_source
                current = self._fresh_holding(source)
                identity = source["holding_identity"]
                self.store.confirm_fingerprint(
                    holding_identity=identity,
                    holding_record_id=current.record_id if current else None,
                    amount=self._money(current.quantity if current else 0),
                    confirmation_hash=self._holding_hash(current),
                    effect_id=effect_id,
                )
            self.store.enqueue_receipt(
                receipt_key=f"effect:{effect_id}:record_only:{preview_hash}",
                receipt_type="record_only",
                effect_id=effect_id,
                payload={
                    "effect_id": effect_id,
                    "account": account,
                    "state": "record_only",
                    "run_id": confirmation["run_id"],
                },
            )
            return {
                "success": True,
                "effect": result,
                "already_applied": False,
                "idempotent_replay": False,
            }

        target_accounts = {
            str(target.get("account") or "")
            for target in recomputed["targets"]
        }
        if not target_accounts.issubset(locked_accounts):
            raise RuntimeError(
                "confirmed target accounts changed outside the locked set; "
                "preview again"
            )

        targets: list[Holding] = []
        mutation_targets: list[HoldingTarget] = []
        befores: list[Optional[Holding]] = []
        compensation_targets: list[Dict[str, Any]] = []
        for target_data, target_row in zip(
            recomputed["targets"],
            recomputed["target_rows"],
            strict=True,
        ):
            confirmed_target = Holding(**target_data)
            target_source = {
                "account": confirmed_target.account,
                "broker": confirmed_target.broker,
                "currency": confirmed_target.currency,
            }
            before = self._fresh_holding(target_source)
            if self._holding_payload(before) != target_row["before"]:
                raise ValueError(
                    "cash holding changed after preview hash validation; "
                    "preview and confirm again"
                )
            owned_fields = (
                {"quantity"}
                if before is not None
                else set(HOLDING_REQUIRED_VALUE_FIELDS) | {
                    "asset_class",
                    "industry",
                }
            )
            target = (
                canonical_holding(before).model_copy(
                    update={"quantity": confirmed_target.quantity}
                )
                if before is not None
                else confirmed_target
            )
            mutation_target = HoldingTarget.from_holdings(
                base=before,
                target=target,
                owned_fields=owned_fields,
            )
            target_payload = CompensationService.serialize_holding(target)
            if target_payload is None:
                raise RuntimeError("cash mutation target serialization failed")
            targets.append(target)
            mutation_targets.append(mutation_target)
            befores.append(before)
            compensation_targets.append({
                "type": "CASH_TARGET_SET",
                "identity": self._identity_payload(
                    target.asset_id,
                    target.account,
                    target.broker,
                ),
                "before": CompensationService.serialize_holding(before),
                "target": target_payload,
                "mutation": mutation_target.to_payload(),
            })

        self.store.update_effect(
            effect_id,
            state="applying",
            fields={"confirmation_json": confirmation},
            event_type="applying",
            event_payload={
                "preview_hash": preview_hash,
                "target_count": len(targets),
                "accounts": sorted(target_accounts),
            },
            expected_states={"previewed"},
            expected_preview_hash=preview_hash,
        )
        already_applied = True
        readbacks: list[Optional[Holding]] = []
        confirmed_target_count = 0
        is_sqlite_cash_flow = (
            getattr(self.storage, "backend_name", None) == "sqlite"
            and effect["effect_kind"] == "cash_flow"
            and recomputed.get("sqlite_preconditions") is not None
        )
        try:
            if is_sqlite_cash_flow:
                already_applied = all(
                    before is not None and holding_owned_fields_match(before, mutation_target)
                    for before, mutation_target in zip(befores, mutation_targets, strict=True)
                )
                sqlite_targets = [
                    {
                        "account": target.account,
                        "broker": target.broker,
                        "asset_id": target.asset_id,
                        "asset_name": target.asset_name,
                        "asset_type": AssetType.CASH.value,
                        "currency": target.currency,
                        "quantity": str(
                            target_row.get("target_quantity")
                            or self._money(target.quantity)
                        ),
                    }
                    for target, target_row in zip(targets, recomputed["target_rows"], strict=True)
                ]
                futu_proof = recomputed.get("futu_posting") or {}
                futu_post_acc = (
                    str(futu_proof["account"])
                    if futu_proof and not futu_proof.get("deleted") and futu_proof.get("reference")
                    else None
                )
                futu_post_ref = (
                    str(futu_proof["reference"])
                    if futu_proof and not futu_proof.get("deleted") and futu_proof.get("reference")
                    else None
                )
                self.storage.holdings.apply_cash_effect_atomic(
                    effect_id=effect_id,
                    effect_version=int(effect["version"]),
                    preview_hash=preview_hash,
                    targets=sqlite_targets,
                    preconditions=recomputed["sqlite_preconditions"],
                    futu_posting_account=futu_post_acc,
                    futu_posting_reference=futu_post_ref,
                )
                for target, mutation_target, target_row in zip(
                    targets, mutation_targets, recomputed["target_rows"], strict=True
                ):
                    target_source = {
                        "account": target.account,
                        "broker": target.broker,
                        "currency": target.currency,
                    }
                    readback = self._fresh_holding(target_source)
                    readbacks.append(readback)
                    dec_readback = self.storage.holdings.find_holding_decimal_row(
                        account=target.account,
                        broker=target.broker,
                        asset_id=target.asset_id,
                    )
                    expected_dec = self._decimal(
                        target_row.get("target_quantity") or self._money(target.quantity)
                    )
                    if (
                        readback is None
                        or dec_readback is None
                        or Decimal(str(dec_readback["quantity"])) != expected_dec
                        or not holding_owned_fields_match(readback, mutation_target)
                    ):
                        raise RuntimeError(
                            "holding fresh readback does not match confirmed target: "
                            f"{self._identity(target.asset_id, target.account, target.broker)}"
                        )
                    confirmed_target_count += 1
            else:
                for target, mutation_target, before in zip(
                    targets,
                    mutation_targets,
                    befores,
                    strict=True,
                ):
                    if (
                        before is None
                        or not holding_owned_fields_match(before, mutation_target)
                    ):
                        self.storage.replace_holding(mutation_target)
                        already_applied = False
                    target_source = {
                        "account": target.account,
                        "broker": target.broker,
                        "currency": target.currency,
                    }
                    readback = self._fresh_holding(target_source)
                    readbacks.append(readback)
                    if (
                        readback is None
                        or not holding_owned_fields_match(readback, mutation_target)
                    ):
                        raise RuntimeError(
                            "holding fresh readback does not match confirmed target: "
                            f"{self._identity(target.asset_id, target.account, target.broker)}"
                        )
                    confirmed_target_count += 1
        except Exception as exc:
            if is_sqlite_cash_flow:
                task = self.compensation.record(
                    operation_type=_SQLITE_RECOVERY_CONFLICT_OP,
                    account=account,
                    related_record_id=effect_id,
                    payload={
                        "manual_resolution_required": True,
                        "effect_id": effect_id,
                        "effect_version": int(effect["version"]),
                        "preview_hash": preview_hash,
                        "reason": "sqlite_atomic_apply_failed",
                        "preconditions": list(recomputed["sqlite_preconditions"]),
                        "targets": [
                            {
                                "type": "SQLITE_RECOVERY_CONFLICT_MANUAL_REVIEW",
                                "identity": item["identity"],
                                "before": item["before"],
                                "target": item["target"],
                            }
                            for item in compensation_targets
                        ],
                    },
                    error=exc,
                )
            else:
                backend_name = getattr(self.storage, "backend_name", None)
                comp_payload: Dict[str, Any] = {
                    "storage_backend": (
                        "feishu"
                        if backend_name in (None, "", "feishu")
                        else str(backend_name)
                    ),
                    "handoff_source": "confirm_apply_failed",
                    "effect_id": effect_id,
                    "effect_version": int(effect["version"]),
                    "preview_hash": preview_hash,
                    "targets": compensation_targets,
                }
                task = self.compensation.record(
                    operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
                    account=account,
                    related_record_id=effect_id,
                    payload=comp_payload,
                    error=exc,
                )
            failed = self.store.update_effect(
                effect_id,
                state="compensation_pending",
                fields={
                    "compensation_task_id": task.task_id,
                    "last_error": str(exc),
                },
                event_type="compensation_created",
                event_payload={
                    "task_id": task.task_id,
                    "error": str(exc),
                    "target_count": len(compensation_targets),
                },
                expected_states={"applying"},
                allow_applying_transition=True,
            )
            receipt_targets = [
                {
                    **dict(item["identity"]),
                    "quantity": item["target"].get("quantity"),
                }
                for item in compensation_targets
            ]
            self.store.enqueue_receipt(
                receipt_key=f"effect:{effect_id}:compensation:{task.task_id}",
                receipt_type="compensation_pending",
                effect_id=effect_id,
                payload={
                    "effect_id": effect_id,
                    "account": account,
                    "state": "compensation_pending",
                    "task_id": task.task_id,
                    "error": str(exc),
                    "target_count": len(receipt_targets),
                    "confirmed_target_count": confirmed_target_count,
                    "unconfirmed_targets": receipt_targets[
                        confirmed_target_count:
                    ],
                },
            )
            return {
                "success": False,
                "status": "compensation_pending",
                "effect": failed,
                "task_id": task.task_id,
                "error": str(exc),
            }

        for target, readback in zip(targets, readbacks):
            self.store.confirm_fingerprint(
                holding_identity=self._identity(
                    target.asset_id,
                    target.account,
                    target.broker,
                ),
                holding_record_id=readback.record_id if readback else None,
                amount=self._money(readback.quantity if readback else 0),
                confirmation_hash=self._holding_hash(readback),
                effect_id=effect_id,
            )
        applied = self.store.update_effect(
            effect_id,
            state="applied",
            fields={"last_error": None},
            event_type="applied",
            event_payload={
                "preview_hash": preview_hash,
                "already_applied": already_applied,
                "target_count": len(targets),
            },
            expected_states={"applying"},
            allow_applying_transition=True,
        )
        _, _, _, correction_id = self._current_cash_flow_source(applied)
        readback_payloads = [
            self._holding_payload(readback) for readback in readbacks
        ]
        if correction_id:
            self.store.enqueue_receipt(
                receipt_key=f"effect:{effect_id}:source_changed:{correction_id}",
                receipt_type="stale",
                effect_id=effect_id,
                payload={
                    "effect_id": effect_id,
                    "account": account,
                    "state": "correction_required",
                    "correction_effect_id": correction_id,
                    "run_id": confirmation["run_id"],
                },
            )
            return {
                "success": False,
                "status": "correction_required",
                "effect": applied,
                "correction_effect_id": correction_id,
                "readback": readback_payloads[0],
                "readbacks": readback_payloads,
            }
        source = verified_source
        self.store.enqueue_receipt(
            receipt_key=f"effect:{effect_id}:applied:{preview_hash}",
            receipt_type="applied",
            effect_id=effect_id,
            payload={
                "effect_id": effect_id,
                "account": account,
                "broker": source["broker"],
                "flow_date": source["flow_date"],
                "currency": source["currency"],
                "signed_amount": source["signed_amount"],
                "before": recomputed["before"],
                "befores": recomputed.get("befores") or [recomputed["before"]],
                "target_source": recomputed["target_source"],
                "targets": recomputed["targets"],
                "warnings": recomputed["warnings"],
                "run_id": confirmation["run_id"],
            },
        )
        return {
            "success": True,
            "effect": applied,
            "already_applied": already_applied,
            "idempotent_replay": False,
            "readback": readback_payloads[0],
            "readbacks": readback_payloads,
        }

    # ========== Path A: SQLite Deterministic Receipt Recovery (v7 §4.4.3(4)) ==========

    @staticmethod
    def _validate_sqlite_preconditions(
        targets: list[Dict[str, Any]],
        preconditions: Any,
    ) -> list[Dict[str, Any]]:
        if not isinstance(preconditions, list) or not preconditions or len(preconditions) != len(targets):
            raise CashFlowEffectConflictError(
                "effect lacks complete sqlite_preconditions matching targets; "
                "use legacy audited resolution on the origin backend",
                code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                status_code=409,
            )
        validated: list[Dict[str, Any]] = []
        for idx, pre in enumerate(preconditions):
            if not isinstance(pre, dict) or set(pre.keys()) != {"exists", "record_id", "row_version"}:
                raise CashFlowEffectConflictError(
                    f"sqlite_preconditions[{idx}] has invalid shape",
                    code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                    status_code=409,
                )
            exists = pre["exists"]
            if type(exists) is not bool:
                raise CashFlowEffectConflictError(
                    f"sqlite_preconditions[{idx}].exists must be bool",
                    code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                    status_code=409,
                )
            if exists:
                if (
                    not isinstance(pre["record_id"], str)
                    or not pre["record_id"].strip()
                    or type(pre["row_version"]) is not int
                    or pre["row_version"] < 1
                ):
                    raise CashFlowEffectConflictError(
                        f"sqlite_preconditions[{idx}] exists=True requires record_id and row_version >= 1",
                        code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                        status_code=409,
                    )
                validated.append({
                    "exists": True,
                    "record_id": pre["record_id"].strip(),
                    "row_version": int(pre["row_version"]),
                })
            else:
                if pre["record_id"] is not None or pre["row_version"] is not None:
                    raise CashFlowEffectConflictError(
                        f"sqlite_preconditions[{idx}] exists=False requires record_id=None and row_version=None",
                        code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                        status_code=409,
                    )
                validated.append({
                    "exists": False,
                    "record_id": None,
                    "row_version": None,
                })
        return validated

    def recover(
        self,
        effect_id: str,
        *,
        dry_run: bool = True,
        confirm: bool = False,
    ) -> Dict[str, Any]:
        """Deterministic SQLite recovery for an interrupted ``applying`` cash_flow effect.

        Invariants (v7 §4.4.3(4), I02 & review memo):
        - Only accepts SQLite backend + ``effect_kind == 'cash_flow'`` +
          ``confirmation.storage_backend == 'sqlite'`` + complete ``sqlite_preconditions[]``
          (supporting both ``exists: true`` updates and ``exists: false`` first-time inserts).
        - Any non-``cash_flow`` or legacy Feishu ``applying`` record without SQLite protocol
          metadata is refused with ``409 LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY``.
        - ``dry_run=True`` (including ``dry_run=True, confirm=True``!) performs STRICTLY ZERO
          writes across all three SQLite databases and ``compensation_tasks.jsonl``.
        - Conflict handoff records a non-auto-replayable ``CASH_FLOW_EFFECT_SQLITE_RECOVERY_CONFLICT``
          task so neither ``pm compensation retry``, ``pm cash-flow effects retry``, nor
          ``pm cash-flow effects audit`` can auto-finalize an independently inserted same-amount
          row or mutate remaining mixed targets without independent verification.
        """
        if not dry_run and not confirm:
            raise ValueError("cash-flow effect recover write requires confirm=True")
        if getattr(self.storage, "backend_name", None) != "sqlite" or not hasattr(self.storage, "holdings"):
            raise CashFlowEffectConflictError(
                "deterministic receipt recovery requires the SQLite primary storage backend; "
                "for legacy Feishu applying effects use resolve-legacy-applying",
                code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                status_code=409,
                details={"effect_id": effect_id, "backend": getattr(self.storage, "backend_name", None)},
            )

        def _evaluate_and_maybe_apply() -> Dict[str, Any]:
            effect = self.store.get_effect(effect_id)
            if not effect:
                raise KeyError(f"cash-flow effect not found: {effect_id}")
            if effect["state"] != "applying":
                raise CashFlowEffectConflictError(
                    f"effect {effect_id} is in state={effect['state']}, expected 'applying'",
                    code="EFFECT_NOT_APPLYING",
                    status_code=409,
                    details={"effect_id": effect_id, "state": effect["state"]},
                )
            if effect["effect_kind"] != "cash_flow":
                raise CashFlowEffectConflictError(
                    f"SQLite receipt recovery only supports effect_kind='cash_flow', got {effect['effect_kind']!r}",
                    code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                    status_code=409,
                    details={"effect_id": effect_id, "effect_kind": effect["effect_kind"]},
                )
            confirmation = dict(effect.get("confirmation") or {})
            if confirmation.get("storage_backend") != "sqlite":
                raise CashFlowEffectConflictError(
                    "effect was not created under the SQLite receipt protocol; "
                    "use resolve-legacy-applying on the legacy backend",
                    code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                    status_code=409,
                    details={"effect_id": effect_id, "storage_backend": confirmation.get("storage_backend")},
                )
            targets = list(effect.get("targets") or [])
            if not targets:
                raise CashFlowEffectConflictError(
                    "applying effect lacks frozen targets",
                    code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                    status_code=409,
                )
            preconditions = self._validate_sqlite_preconditions(
                targets,
                confirmation.get("sqlite_preconditions"),
            )
            existing_tasks = self._existing_compensation_tasks_for_effect(effect_id)
            matched_conflict_task: Optional[Dict[str, Any]] = None
            if effect.get("compensation_task_id") and not existing_tasks:
                raise CashFlowEffectConflictError(
                    f"applying effect {effect_id} references missing compensation_task_id="
                    f"{effect.get('compensation_task_id')}",
                    code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                    status_code=409,
                    details={
                        "effect_id": effect_id,
                        "compensation_task_id": effect.get("compensation_task_id"),
                    },
                )
            if existing_tasks:
                matched_conflict_task = self._match_interrupted_sqlite_conflict_task(
                    effect,
                    targets,
                    existing_tasks,
                )
                if matched_conflict_task is None or (
                    effect.get("compensation_task_id")
                    and str(effect.get("compensation_task_id")) != str(matched_conflict_task["task_id"])
                ):
                    raise CashFlowEffectConflictError(
                        f"effect {effect_id} has ambiguous or incompatible compensation task(s); "
                        "SQLite recovery refused",
                        code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                        status_code=409,
                        details={
                            "effect_id": effect_id,
                            "task_ids": [t.get("task_id") for t in existing_tasks],
                        },
                    )

            receipt = self.storage.holdings.get_effect_apply_receipt(effect_id)
            conflicts: list[Dict[str, Any]] = []
            reason = ""
            if receipt is not None:
                if (
                    int(receipt["effect_version"]) == int(effect["version"])
                    and str(receipt["preview_hash"]) == str(effect.get("preview_hash") or "")
                ):
                    resolution = "finalize_applied"
                    reason = "sqlite_receipt_verified"
                else:
                    resolution = "compensation_required"
                    reason = "sqlite_receipt_mismatch"
                    conflicts.append({
                        "kind": "receipt_mismatch",
                        "expected_version": int(effect["version"]),
                        "receipt_version": int(receipt["effect_version"]),
                        "expected_preview_hash": effect.get("preview_hash"),
                        "receipt_preview_hash": receipt["preview_hash"],
                    })
            else:
                for idx, (target, pre) in enumerate(zip(targets, preconditions, strict=True)):
                    acc = str(target.get("account") or "")
                    brk = str(target.get("broker") or "")
                    aid = str(target.get("asset_id") or "")
                    live = self.storage.holdings.find_holding_decimal_row(
                        account=acc,
                        broker=brk,
                        asset_id=aid,
                    )
                    if pre["exists"]:
                        if (
                            live is None
                            or str(live["record_id"]) != pre["record_id"]
                            or int(live["row_version"]) != int(pre["row_version"])
                        ):
                            conflicts.append({
                                "index": idx,
                                "kind": "existing_row_drifted",
                                "account": acc,
                                "broker": brk,
                                "asset_id": aid,
                                "expected": pre,
                                "live": (
                                    {
                                        "exists": True,
                                        "record_id": live["record_id"],
                                        "row_version": int(live["row_version"]),
                                        "quantity": live["quantity"],
                                    }
                                    if live is not None
                                    else {"exists": False, "record_id": None, "row_version": None}
                                ),
                            })
                    else:
                        if live is not None:
                            conflicts.append({
                                "index": idx,
                                "kind": "concurrent_row_inserted_without_receipt",
                                "account": acc,
                                "broker": brk,
                                "asset_id": aid,
                                "expected": pre,
                                "live": {
                                    "exists": True,
                                    "record_id": live["record_id"],
                                    "row_version": int(live["row_version"]),
                                    "quantity": live["quantity"],
                                },
                            })
                    broker_conflicts = find_account_broker_conflicts(
                        normalize_broker_identity(brk),
                        self._sqlite_account_holding_brokers(acc),
                    )
                    if broker_conflicts:
                        conflicts.append({
                            "index": idx,
                            "kind": "conflicting_broker_alias_exists",
                            "account": acc,
                            "broker": brk,
                            "asset_id": aid,
                            "expected": pre,
                            "conflicts": broker_conflicts,
                        })
                if not conflicts:
                    resolution = "reset_stale_repreview"
                    reason = "no_receipt_and_preconditions_intact"
                else:
                    resolution = "compensation_required"
                    reason = "no_receipt_and_preconditions_drifted"

            if matched_conflict_task is not None:
                if resolution == "finalize_applied":
                    raise CashFlowEffectConflictError(
                        f"effect {effect_id} has both an apply receipt and an existing conflict task "
                        f"{matched_conflict_task['task_id']}; manual intervention required",
                        code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                        status_code=409,
                        details={
                            "effect_id": effect_id,
                            "task_id": matched_conflict_task["task_id"],
                        },
                    )
                if resolution == "reset_stale_repreview":
                    resolution = "compensation_required"
                    reason = "interrupted_compensation_handoff"

            # STRICT dry_run=True ZERO WRITE across all 3 branches (even if confirm=True!)
            if dry_run:
                return {
                    "success": True,
                    "dry_run": True,
                    "applied": False,
                    "effect_id": effect_id,
                    "resolution": resolution,
                    "reason": reason,
                    "receipt": receipt,
                    "preconditions": preconditions,
                    "conflicts": conflicts,
                    **(
                        {
                            "existing_task_id": matched_conflict_task["task_id"],
                            "handoff_resume": True,
                        }
                        if matched_conflict_task is not None
                        else {}
                    ),
                    "effect": effect,
                }

            # Real write (dry_run=False and confirm=True)
            if resolution == "finalize_applied":
                readback_payloads: list[Dict[str, Any]] = []
                for target in targets:
                    source_lookup = {
                        "account": str(target["account"]),
                        "broker": str(target["broker"]),
                        "currency": str(target["currency"]),
                    }
                    readback = self._fresh_holding(source_lookup)
                    if readback is None:
                        raise RuntimeError(
                            f"receipt verified for {effect_id} but target holding is missing: "
                            f"{target['account']}/{target['broker']}/{target['asset_id']}"
                        )
                    self.store.confirm_fingerprint(
                        holding_identity=self._identity(
                            str(target["asset_id"]),
                            str(target["account"]),
                            str(target["broker"]),
                        ),
                        holding_record_id=readback.record_id,
                        amount=self._money(readback.quantity),
                        confirmation_hash=self._holding_hash(readback),
                        effect_id=effect_id,
                    )
                    readback_payloads.append(self._holding_payload(readback))
                updated = self.store.update_effect(
                    effect_id,
                    state="applied",
                    fields={"last_error": None},
                    event_type="recovered_applied",
                    event_payload={
                        "resolution": resolution,
                        "receipt_applied_at_utc": receipt["applied_at_utc"],
                        "preview_hash": effect.get("preview_hash"),
                    },
                    expected_states={"applying"},
                    allow_applying_transition=True,
                )
                return {
                    "success": True,
                    "dry_run": False,
                    "applied": True,
                    "effect_id": effect_id,
                    "resolution": resolution,
                    "reason": reason,
                    "receipt": receipt,
                    "readbacks": readback_payloads,
                    "effect": updated,
                }

            if resolution == "reset_stale_repreview":
                cleaned_confirmation = dict(confirmation)
                released_posting = cleaned_confirmation.pop("futu_posting", None)
                updated = self.store.update_effect(
                    effect_id,
                    state="stale",
                    fields={
                        "confirmation_json": cleaned_confirmation,
                        "last_error": None,
                    },
                    event_type="recovered_reset_stale",
                    event_payload={
                        "resolution": resolution,
                        "futu_posting_released": bool(released_posting),
                        "released_reference": (
                            released_posting.get("reference")
                            if isinstance(released_posting, dict)
                            else None
                        ),
                    },
                    expected_states={"applying"},
                    allow_applying_transition=True,
                )
                return {
                    "success": True,
                    "dry_run": False,
                    "applied": True,
                    "effect_id": effect_id,
                    "resolution": resolution,
                    "reason": reason,
                    "futu_posting_released": bool(released_posting),
                    "effect": updated,
                }

            # resolution == "compensation_required"
            # Record a NON-auto-replayable conflict task so neither compensation retry
            # nor effect retry/audit can auto-finalize an unverified same-amount row
            # or mutate remaining mixed targets. Reuse the unique matching task if a
            # prior handoff crashed after JSONL append and before update_effect.
            if matched_conflict_task is not None:
                conflict_task_id = str(matched_conflict_task["task_id"])
                handoff_resumed = True
            else:
                conflict_task = self.compensation.record(
                    operation_type=_SQLITE_RECOVERY_CONFLICT_OP,
                    account=str(effect["account"]),
                    related_record_id=effect_id,
                    payload={
                        "manual_resolution_required": True,
                        "effect_id": effect_id,
                        "effect_version": int(effect["version"]),
                        "preview_hash": effect.get("preview_hash"),
                        "reason": reason,
                        "preconditions": preconditions,
                        "conflicts": conflicts,
                        "targets": [
                            {
                                "type": "SQLITE_RECOVERY_CONFLICT_MANUAL_REVIEW",
                                "identity": self._identity_payload(
                                    str(target.get("asset_id") or ""),
                                    str(target.get("account") or ""),
                                    str(target.get("broker") or ""),
                                ),
                                "target": dict(target),
                                "precondition": pre,
                            }
                            for target, pre in zip(targets, preconditions, strict=True)
                        ],
                    },
                    error=RuntimeError(f"SQLite recovery conflict ({reason}): {len(conflicts)} conflict(s)"),
                )
                conflict_task_id = conflict_task.task_id
                handoff_resumed = False
            updated = self.store.update_effect(
                effect_id,
                state="compensation_pending",
                fields={
                    "compensation_task_id": conflict_task_id,
                    "last_error": f"SQLite recovery conflict ({reason}); manual review required",
                },
                event_type="recovered_compensation_required",
                event_payload={
                    "resolution": resolution,
                    "reason": reason,
                    "task_id": conflict_task_id,
                    "handoff_resumed": handoff_resumed,
                    "conflicts": conflicts,
                },
                expected_states={"applying"},
                allow_applying_transition=True,
            )
            return {
                "success": True,
                "dry_run": False,
                "applied": True,
                "effect_id": effect_id,
                "resolution": resolution,
                "reason": reason,
                "task_id": conflict_task_id,
                "handoff_resumed": handoff_resumed,
                "conflicts": conflicts,
                "effect": updated,
            }

        if dry_run:
            return _evaluate_and_maybe_apply()

        q_dir = self._quiesce_data_dir()
        with host_quiesce_shared(data_dir=q_dir), process_lock("cash-flow-effects:scanner", data_dir=q_dir):
            initial = self.store.get_effect(effect_id)
            if not initial:
                raise KeyError(f"cash-flow effect not found: {effect_id}")
            locked_accounts = sorted(self._effect_accounts(initial))
            with ExitStack() as lock_stack:
                for account in locked_accounts:
                    lock_stack.enter_context(process_lock(account_lock_key(account), data_dir=q_dir))
                lock_stack.enter_context(
                    process_lock(f"cash-flow-effect:{effect_id}", data_dir=q_dir)
                )
                return _evaluate_and_maybe_apply()

    # ========== Path B: Legacy Feishu Per-Target Audited Resolution (v7 §4.4.3(4), I01) ==========

    def _observe_legacy_applying_targets(
        self,
        effect: Dict[str, Any],
    ) -> tuple[list[Dict[str, Any]], str, list[str], list[Dict[str, Any]]]:
        targets = list(effect.get("targets") or [])
        if not targets:
            raise ValueError(f"applying effect {effect['effect_id']} has no frozen targets")
        raw_before = effect.get("before")
        if isinstance(raw_before, list):
            before_list = list(raw_before)
        elif isinstance(raw_before, dict):
            before_list = [raw_before]
        else:
            before_list = []
        before_by_identity: dict[tuple[str, str, str], Dict[str, Any]] = {}
        for item in before_list:
            if isinstance(item, dict):
                key = (
                    str(item.get("account") or ""),
                    str(item.get("broker") or ""),
                    str(item.get("asset_id") or ""),
                )
                before_by_identity[key] = item

        observed_targets: list[Dict[str, Any]] = []
        live_bindings: list[Dict[str, Any]] = []
        for idx, target in enumerate(targets):
            acc = str(target.get("account") or "")
            brk = str(target.get("broker") or "")
            aid = str(target.get("asset_id") or "")
            ccy = str(target.get("currency") or "")
            before_item = before_by_identity.get((acc, brk, aid))
            if before_item is None and idx < len(before_list) and isinstance(before_list[idx], dict):
                before_item = before_list[idx]
            before_bal = (
                self._money(before_item.get("quantity", 0))
                if isinstance(before_item, dict) and before_item.get("quantity") is not None
                else None
            )
            target_bal = self._money(target.get("quantity", 0))
            live_holding = self._fresh_holding({
                "account": acc,
                "broker": brk,
                "currency": ccy,
            })
            live_bal = self._money(live_holding.quantity if live_holding is not None else 0)
            matches_before = (before_bal is not None) and (live_bal == before_bal)
            matches_target = live_bal == target_bal
            observed_targets.append({
                "account": acc,
                "broker": brk,
                "asset_id": aid,
                "currency": ccy,
                "before_balance": before_bal,
                "target_balance": target_bal,
                "live_balance": live_bal,
                "live_exists": live_holding is not None,
                "live_record_id": live_holding.record_id if live_holding is not None else None,
                "matches_before": matches_before,
                "matches_target": matches_target,
            })
            live_bindings.append({
                "target": target,
                "before_item": before_item,
                "live_holding": live_holding,
                "matches_before": matches_before,
                "matches_target": matches_target,
            })

        observed_targets.sort(key=lambda item: (item["account"], item["broker"], item["asset_id"]))
        digest = sha256_json({
            "contract": "pm.legacy_applying_observed_snapshot.v1",
            "effect_id": effect["effect_id"],
            "version": int(effect["version"]),
            "targets": [
                {
                    "account": t["account"],
                    "broker": t["broker"],
                    "asset_id": t["asset_id"],
                    "before_balance": t["before_balance"],
                    "target_balance": t["target_balance"],
                    "live_balance": t["live_balance"],
                    "live_exists": t["live_exists"],
                    "live_record_id": t["live_record_id"],
                }
                for t in observed_targets
            ],
        })
        all_match_target = all(t["matches_target"] for t in observed_targets)
        all_match_before = all(t["matches_before"] for t in observed_targets)
        allowed_decisions = ["mark_compensation_pending"]
        if all_match_target:
            allowed_decisions.insert(0, "mark_applied")
        if all_match_before:
            allowed_decisions.insert(0, "mark_stale")
        return observed_targets, digest, allowed_decisions, live_bindings

    def resolve_legacy_applying(
        self,
        effect_id: str,
        *,
        decision: str,
        reason: str,
        observed_snapshot_digest: Optional[str] = None,
        observed_balance: Any = None,
        dry_run: bool = True,
        confirm: bool = False,
    ) -> Dict[str, Any]:
        """Per-target audited resolution for legacy Feishu ``applying`` effects (v7 §4.4.3(4) Path B).

        Rules:
        - Default ``dry_run=True`` reads every target fresh, renders per-target
          ``(before_balance, target_balance, live_balance)``, issues
          ``observed_snapshot_digest``, and performs zero writes.
        - Single-target ``observed_balance`` shorthand is converted internally to full
          per-target verification (rejected on multi-target effects).
        - ``confirm=True`` re-reads all targets under locks and fails closed with
          ``409 STALE_OBSERVED_SNAPSHOT`` if ANY target drifted since preview.
        - ``mark_applied`` is allowed ONLY when EVERY target equals ``target_balance``.
        - ``mark_stale`` is allowed ONLY when EVERY target equals ``before_balance``.
        - Partial writes (e.g., ``(120, 50) -> (100, 70)`` interrupted at ``(100, 50)``)
          or third balances (e.g. ``115``) forbid ``mark_applied`` and ``mark_stale``;
          only ``mark_compensation_pending`` is permitted (recording per-target state so
          subsequent compensation skips already-achieved targets and writes only remaining ones).
        """
        valid_decisions = {"mark_applied", "mark_stale", "mark_compensation_pending"}
        if decision not in valid_decisions:
            raise ValueError(
                f"invalid legacy applying decision: {decision!r}; expected one of {sorted(valid_decisions)}"
            )
        cleaned_reason = str(reason or "").strip()
        if not cleaned_reason:
            raise ValueError("resolve-legacy-applying requires a non-empty reason")
        if not dry_run and not confirm:
            raise ValueError("resolve-legacy-applying write requires confirm=True")
        backend_name = getattr(self.storage, "backend_name", None)
        if backend_name != "feishu" or (
            hasattr(self.storage, "holdings")
            and hasattr(self.storage.holdings, "get_effect_apply_receipt")
        ):
            raise CashFlowEffectConflictError(
                "resolve-legacy-applying is restricted to legacy Feishu backend effects; "
                "use recover for SQLite effects",
                code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                status_code=409,
                details={"effect_id": effect_id, "backend": backend_name},
            )

        def _run() -> Dict[str, Any]:
            effect = self.store.get_effect(effect_id)
            if not effect:
                raise KeyError(f"cash-flow effect not found: {effect_id}")
            if effect["state"] != "applying":
                raise CashFlowEffectConflictError(
                    f"effect {effect_id} is in state={effect['state']}, expected 'applying'",
                    code="EFFECT_NOT_APPLYING",
                    status_code=409,
                    details={"effect_id": effect_id, "state": effect["state"]},
                )
            confirmation = dict(effect.get("confirmation") or {})
            if (
                self._is_sqlite_protocol_effect(effect)
                or confirmation.get("storage_backend") not in (None, "", "feishu")
            ):
                raise CashFlowEffectConflictError(
                    "resolve-legacy-applying refuses effects created under SQLite or non-Feishu protocol; "
                    "use recover on the SQLite backend",
                    code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                    status_code=409,
                    details={
                        "effect_id": effect_id,
                        "storage_backend": confirmation.get("storage_backend"),
                        "has_sqlite_preconditions": "sqlite_preconditions" in confirmation,
                    },
                )
            if effect.get("compensation_task_id"):
                raise CashFlowEffectConflictError(
                    f"effect {effect_id} already has compensation_task_id={effect.get('compensation_task_id')}; "
                    "resolve-legacy-applying only handles task-less legacy Feishu applying effects",
                    code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                    status_code=409,
                    details={
                        "effect_id": effect_id,
                        "compensation_task_id": effect.get("compensation_task_id"),
                    },
                )
            existing_tasks = self._existing_compensation_tasks_for_effect(effect_id)
            resumed_handoff_task: Optional[Dict[str, Any]] = None
            if existing_tasks:
                resumed_handoff_task = self._match_interrupted_legacy_handoff_task(
                    effect,
                    existing_tasks,
                )
                if resumed_handoff_task is None:
                    raise CashFlowEffectConflictError(
                        f"effect {effect_id} already has ambiguous or incompatible compensation task(s); "
                        "resolve-legacy-applying refused",
                        code="LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY",
                        status_code=409,
                        details={
                            "effect_id": effect_id,
                            "task_ids": [t.get("task_id") for t in existing_tasks],
                        },
                    )
            observed_targets, live_digest, allowed_decisions, live_bindings = (
                self._observe_legacy_applying_targets(effect)
            )
            if resumed_handoff_task is not None:
                resumed_status = str(resumed_handoff_task.get("status") or "")
                all_match_target = all(t["matches_target"] for t in observed_targets)
                if resumed_status == "RESOLVED":
                    allowed_decisions = (
                        ["mark_applied", "mark_compensation_pending"]
                        if all_match_target
                        else ["mark_compensation_pending"]
                    )
                else:
                    allowed_decisions = ["mark_compensation_pending"]
            if observed_balance is not None:
                if len(observed_targets) != 1:
                    raise ValueError(
                        "observed_balance shorthand is only valid for single-target effects; "
                        "use observed_snapshot_digest for multi-target effects"
                    )
                expected_bal = self._money(observed_balance)
                if observed_targets[0]["live_balance"] != expected_bal:
                    raise CashFlowEffectConflictError(
                        f"observed_balance={expected_bal} disagrees with live balance "
                        f"{observed_targets[0]['live_balance']}",
                        code="STALE_OBSERVED_SNAPSHOT",
                        status_code=409,
                        details={
                            "expected_balance": expected_bal,
                            "live_balance": observed_targets[0]["live_balance"],
                            "observed_targets": observed_targets,
                        },
                    )
            if observed_snapshot_digest is not None:
                if str(observed_snapshot_digest).strip() != live_digest:
                    raise CashFlowEffectConflictError(
                        "observed_snapshot_digest is stale; one or more targets changed",
                        code="STALE_OBSERVED_SNAPSHOT",
                        status_code=409,
                        details={
                            "provided_digest": observed_snapshot_digest,
                            "current_digest": live_digest,
                            "observed_targets": observed_targets,
                        },
                    )

            decision_valid = decision in allowed_decisions
            if dry_run:
                return {
                    "success": True,
                    "dry_run": True,
                    "applied": False,
                    "effect_id": effect_id,
                    "decision": decision,
                    "decision_valid": decision_valid,
                    "allowed_decisions": allowed_decisions,
                    "observed_snapshot_digest": live_digest,
                    "observed_targets": observed_targets,
                    "reason": cleaned_reason,
                    "phase0_cleared": (decision == "mark_applied" and decision_valid),
                    **(
                        {
                            "handoff_resume": True,
                            "existing_task_id": resumed_handoff_task["task_id"],
                            "existing_task_status": resumed_handoff_task.get("status"),
                        }
                        if resumed_handoff_task is not None
                        else {}
                    ),
                }

            if observed_snapshot_digest is None and observed_balance is None:
                raise ValueError(
                    "resolve-legacy-applying confirm requires observed_snapshot_digest "
                    "(or observed_balance for single-target effects)"
                )
            if not decision_valid:
                raise CashFlowEffectConflictError(
                    f"decision={decision!r} is rejected by per-target evidence; "
                    f"allowed={allowed_decisions}",
                    code="LEGACY_DECISION_EVIDENCE_MISMATCH",
                    status_code=409,
                    details={
                        "decision": decision,
                        "allowed_decisions": allowed_decisions,
                        "observed_targets": observed_targets,
                    },
                )

            audit_payload = {
                "decision": decision,
                "reason": cleaned_reason,
                "observed_snapshot_digest": live_digest,
                "observed_targets": observed_targets,
                "before": effect.get("before"),
                "targets": effect.get("targets"),
            }
            if decision == "mark_applied":
                if resumed_handoff_task is not None:
                    for target_spec in list((resumed_handoff_task.get("payload") or {}).get("targets") or []):
                        mutation_payload = target_spec.get("mutation")
                        if not isinstance(mutation_payload, dict):
                            raise RuntimeError("resolved compensation target is invalid")
                        mutation = HoldingTarget.from_payload(mutation_payload)
                        target_h = mutation.to_holding()
                        live_check = self._fresh_holding({
                            "account": target_h.account,
                            "broker": target_h.broker,
                            "currency": target_h.currency,
                        })
                        if live_check is None or not holding_owned_fields_match(live_check, mutation):
                            raise CashFlowEffectConflictError(
                                "resolved handoff task target disagrees with live holding",
                                code="STALE_OBSERVED_SNAPSHOT",
                                status_code=409,
                                details={
                                    "effect_id": effect_id,
                                    "task_id": resumed_handoff_task["task_id"],
                                },
                            )
                for binding in live_bindings:
                    t = binding["target"]
                    live_h = binding["live_holding"]
                    self.store.confirm_fingerprint(
                        holding_identity=self._identity(
                            str(t["asset_id"]),
                            str(t["account"]),
                            str(t["broker"]),
                        ),
                        holding_record_id=live_h.record_id if live_h is not None else None,
                        amount=self._money(live_h.quantity if live_h is not None else 0),
                        confirmation_hash=self._holding_hash(live_h),
                        effect_id=effect_id,
                    )
                apply_fields: Dict[str, Any] = {"last_error": None}
                apply_event_payload = dict(audit_payload)
                if resumed_handoff_task is not None:
                    apply_fields["compensation_task_id"] = resumed_handoff_task["task_id"]
                    apply_event_payload["task_id"] = resumed_handoff_task["task_id"]
                    apply_event_payload["handoff_resumed"] = True
                updated = self.store.update_effect(
                    effect_id,
                    state="applied",
                    fields=apply_fields,
                    event_type="legacy_applying_resolved",
                    event_payload=apply_event_payload,
                    expected_states={"applying"},
                    allow_applying_transition=True,
                )
                return {
                    "success": True,
                    "dry_run": False,
                    "applied": True,
                    "effect_id": effect_id,
                    "decision": decision,
                    "observed_snapshot_digest": live_digest,
                    "observed_targets": observed_targets,
                    **(
                        {
                            "task_id": resumed_handoff_task["task_id"],
                            "handoff_resumed": True,
                        }
                        if resumed_handoff_task is not None
                        else {}
                    ),
                    "effect": updated,
                }

            if decision == "mark_stale":
                conf = dict(effect.get("confirmation") or {})
                conf.pop("futu_posting", None)
                updated = self.store.update_effect(
                    effect_id,
                    state="stale",
                    fields={
                        "confirmation_json": conf,
                        "last_error": None,
                    },
                    event_type="legacy_applying_resolved",
                    event_payload=audit_payload,
                    expected_states={"applying"},
                    allow_applying_transition=True,
                )
                return {
                    "success": True,
                    "dry_run": False,
                    "applied": True,
                    "effect_id": effect_id,
                    "decision": decision,
                    "observed_snapshot_digest": live_digest,
                    "observed_targets": observed_targets,
                    "effect": updated,
                }

            # decision == "mark_compensation_pending"
            # Build per-target compensation specs so already-reached targets skip writes
            # (already_applied) and only remaining targets are written when retried.
            comp_targets: list[Dict[str, Any]] = []
            for binding in live_bindings:
                target_dict = dict(binding["target"])
                target_holding = Holding(**target_dict)
                live_h = binding["live_holding"]
                base_for_mutation = live_h
                owned_fields = (
                    {"quantity"}
                    if base_for_mutation is not None
                    else set(HOLDING_REQUIRED_VALUE_FIELDS) | {"asset_class", "industry"}
                )
                desired_holding = (
                    canonical_holding(base_for_mutation).model_copy(
                        update={"quantity": target_holding.quantity}
                    )
                    if base_for_mutation is not None
                    else target_holding
                )
                mutation = HoldingTarget.from_holdings(
                    base=base_for_mutation,
                    target=desired_holding,
                    owned_fields=owned_fields,
                )
                serialized_desired = CompensationService.serialize_holding(desired_holding)
                comp_targets.append({
                    "type": "CASH_TARGET_SET",
                    "identity": self._identity_payload(
                        desired_holding.asset_id,
                        desired_holding.account,
                        desired_holding.broker,
                    ),
                    "before": CompensationService.serialize_holding(live_h),
                    "target": serialized_desired,
                    "mutation": mutation.to_payload(),
                    "legacy_observed_status": (
                        "already_reached" if binding["matches_target"] else "pending_write"
                    ),
                })
            if resumed_handoff_task is not None:
                handoff_task_id = str(resumed_handoff_task["task_id"])
                handoff_resumed = True
            else:
                task = self.compensation.record(
                    operation_type="CASH_FLOW_EFFECT_TARGETS_INCOMPLETE",
                    account=str(effect["account"]),
                    related_record_id=effect_id,
                    payload={
                        "storage_backend": "feishu",
                        "handoff_source": "resolve_legacy_applying",
                        "effect_id": effect_id,
                        "effect_version": int(effect["version"]),
                        "targets": comp_targets,
                        "legacy_audit": audit_payload,
                    },
                    error=RuntimeError(f"legacy applying resolved to compensation: {cleaned_reason}"),
                )
                handoff_task_id = task.task_id
                handoff_resumed = False
            updated = self.store.update_effect(
                effect_id,
                state="compensation_pending",
                fields={
                    "compensation_task_id": handoff_task_id,
                    "last_error": f"legacy applying transferred to compensation: {cleaned_reason}",
                },
                event_type="legacy_applying_resolved",
                event_payload={
                    **audit_payload,
                    "task_id": handoff_task_id,
                    **({"handoff_resumed": True} if handoff_resumed else {}),
                },
                expected_states={"applying"},
                allow_applying_transition=True,
            )
            return {
                "success": True,
                "dry_run": False,
                "applied": True,
                "effect_id": effect_id,
                "decision": decision,
                "task_id": handoff_task_id,
                **({"handoff_resumed": True} if handoff_resumed else {}),
                "observed_snapshot_digest": live_digest,
                "observed_targets": observed_targets,
                "effect": updated,
            }

        if dry_run:
            return _run()

        q_dir = self._quiesce_data_dir()
        with host_quiesce_shared(data_dir=q_dir), process_lock("cash-flow-effects:scanner", data_dir=q_dir):
            initial = self.store.get_effect(effect_id)
            if not initial:
                raise KeyError(f"cash-flow effect not found: {effect_id}")
            locked_accounts = sorted(self._effect_accounts(initial))
            with ExitStack() as lock_stack:
                for account in locked_accounts:
                    lock_stack.enter_context(process_lock(account_lock_key(account), data_dir=q_dir))
                lock_stack.enter_context(
                    process_lock(f"cash-flow-effect:{effect_id}", data_dir=q_dir)
                )
                return _run()

    def record_only(self, effect_id: str, *, confirm: bool) -> Dict[str, Any]:
        if not confirm:
            raise ValueError("record-only requires confirm=True")
        preview = self.preview(effect_id)
        if preview["mode"] != "record_only":
            raise ValueError("effect is not eligible for record-only")
        return self.confirm(
            effect_id,
            preview_hash=preview["preview_hash"],
            confirm=True,
        )

    def _existing_compensation_tasks_for_effect(self, effect_id: str) -> list[Dict[str, Any]]:
        if not self.compensation.queue_file.exists():
            return []
        return [
            task
            for task in self.compensation.list_tasks(include_resolved=True)
            if str(task.get("related_record_id") or "") == effect_id
        ]

    def _normalized_target_signature(
        self,
        items: list[Dict[str, Any]],
    ) -> Optional[list[tuple[str, str, str, str, str]]]:
        if not isinstance(items, list) or not items:
            return None
        signature: list[tuple[str, str, str, str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                return None
            if "identity" in item and isinstance(item.get("target"), dict):
                ident = item.get("identity") or {}
                tgt = item["target"]
                acc = str(ident.get("account") or tgt.get("account") or "")
                brk = str(ident.get("broker") or tgt.get("broker") or "")
                aid = str(ident.get("asset_id") or tgt.get("asset_id") or "")
                ccy = str(tgt.get("currency") or "").upper()
                raw_qty = tgt.get("quantity")
            else:
                acc = str(item.get("account") or "")
                brk = str(item.get("broker") or "")
                aid = str(item.get("asset_id") or "")
                ccy = str(item.get("currency") or "").upper()
                raw_qty = item.get("quantity")
            if not acc or not brk or not aid or not ccy or raw_qty is None:
                return None
            try:
                qty_str = self._money(raw_qty)
            except Exception:
                return None
            signature.append((acc, brk, aid, ccy, qty_str))
        signature.sort()
        return signature

    def _match_interrupted_sqlite_conflict_task(
        self,
        effect: Dict[str, Any],
        targets: list[Dict[str, Any]],
        existing_tasks: list[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        if len(existing_tasks) != 1:
            return None
        task = existing_tasks[0]
        if task.get("operation_type") != _SQLITE_RECOVERY_CONFLICT_OP:
            return None
        if task.get("supported"):
            return None
        if str(task.get("account") or "") != str(effect["account"]):
            return None
        payload = task.get("payload")
        if not isinstance(payload, dict) or payload.get("manual_resolution_required") is not True:
            return None
        if str(payload.get("effect_id") or "") != str(effect["effect_id"]):
            return None
        try:
            task_version = int(payload.get("effect_version"))
        except (TypeError, ValueError):
            return None
        if task_version != int(effect["version"]):
            return None
        if str(payload.get("preview_hash") or "") != str(effect.get("preview_hash") or ""):
            return None
        expected_sig = self._normalized_target_signature(targets)
        task_sig = self._normalized_target_signature(list(payload.get("targets") or []))
        if expected_sig is None or task_sig != expected_sig:
            return None
        return task

    def _verify_legacy_confirm_task_befores(
        self,
        effect: Dict[str, Any],
        task_targets: list[Dict[str, Any]],
    ) -> bool:
        effect_targets = list(effect.get("targets") or [])
        if not effect_targets or len(task_targets) != len(effect_targets):
            return False
        raw_before = effect.get("before")
        if isinstance(raw_before, list):
            before_list = list(raw_before)
        elif isinstance(raw_before, dict):
            before_list = [raw_before]
        else:
            return False
        if len(before_list) != len(effect_targets):
            return False
        before_by_identity: dict[tuple[str, str, str], Dict[str, Any]] = {}
        for item in before_list:
            if not isinstance(item, dict):
                return False
            acc = str(item.get("account") or "")
            brk = str(item.get("broker") or "")
            aid = str(item.get("asset_id") or "")
            if acc and brk and aid:
                before_by_identity[(acc, brk, aid)] = item

        expected_before_by_key: dict[tuple[str, str, str], Dict[str, Any]] = {}
        for idx, target in enumerate(effect_targets):
            if not isinstance(target, dict):
                return False
            key = (
                str(target.get("account") or ""),
                str(target.get("broker") or ""),
                str(target.get("asset_id") or ""),
            )
            if not all(key) or key in expected_before_by_key:
                return False
            before_item = before_by_identity.get(key)
            if before_item is None:
                candidate = before_list[idx]
                cand_ident = (
                    str(candidate.get("account") or ""),
                    str(candidate.get("broker") or ""),
                    str(candidate.get("asset_id") or ""),
                )
                if any(cand_ident) and cand_ident != key:
                    return False
                before_item = candidate
            if before_item.get("quantity") is None:
                return False
            expected_before_by_key[key] = before_item

        seen_keys: set[tuple[str, str, str]] = set()
        for target_spec in task_targets:
            if not isinstance(target_spec, dict):
                return False
            if compensation_target_has_sqlite_evidence(target_spec):
                return False
            if target_spec.get("type") != "CASH_TARGET_SET":
                return False
            ident = target_spec.get("identity")
            if not isinstance(ident, dict):
                return False
            key = (
                str(ident.get("account") or ""),
                str(ident.get("broker") or ""),
                str(ident.get("asset_id") or ""),
            )
            if key not in expected_before_by_key or key in seen_keys:
                return False
            seen_keys.add(key)
            before_item = expected_before_by_key[key]
            mutation_payload = target_spec.get("mutation")
            if not isinstance(mutation_payload, dict):
                return False
            try:
                mutation = HoldingTarget.from_payload(mutation_payload)
                expected_qty = self._money(before_item.get("quantity"))
            except Exception:
                return False
            if (
                str(mutation.identity.account) != key[0]
                or str(mutation.identity.broker) != key[1]
                or str(mutation.identity.asset_id) != key[2]
            ):
                return False
            if CompensationService.serialize_holding(mutation.to_holding()) != target_spec.get("target"):
                return False
            expected_rec_id = before_item.get("record_id")
            if (expected_rec_id is not None or mutation.base_record_id is not None) and (
                str(mutation.base_record_id or "") != str(expected_rec_id or "")
            ):
                return False
            task_before = target_spec.get("before")
            if task_before is None:
                if expected_rec_id is not None or expected_qty != "0.00":
                    return False
            elif isinstance(task_before, dict):
                if (
                    str(task_before.get("account") or "") != key[0]
                    or str(task_before.get("broker") or "") != key[1]
                    or str(task_before.get("asset_id") or "") != key[2]
                ):
                    return False
                try:
                    task_before_qty = self._money(task_before.get("quantity"))
                except Exception:
                    return False
                if task_before_qty != expected_qty:
                    return False
                if "record_id" in task_before and (
                    str(task_before.get("record_id") or "") != str(expected_rec_id or "")
                ):
                    return False
            else:
                return False
        return len(seen_keys) == len(expected_before_by_key)

    def _match_interrupted_legacy_handoff_task(
        self,
        effect: Dict[str, Any],
        existing_tasks: list[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        if len(existing_tasks) != 1:
            return None
        task = existing_tasks[0]
        if (
            self._is_manual_review_conflict_task(task)
            or self._is_sqlite_protocol_compensation_task(task)
            or self._is_unproven_legacy_first_insert_compensation_task(task)
        ):
            return None
        if task.get("operation_type") != "CASH_FLOW_EFFECT_TARGETS_INCOMPLETE":
            return None
        if not task.get("supported"):
            return None
        if str(task.get("account") or "") != str(effect["account"]):
            return None
        payload = task.get("payload")
        if not isinstance(payload, dict):
            return None
        handoff_source = payload.get("handoff_source")
        if "handoff_source" in payload and handoff_source not in {
            "resolve_legacy_applying",
            "confirm_apply_failed",
        }:
            return None
        if "effect_id" in payload and str(payload.get("effect_id") or "") != str(effect["effect_id"]):
            return None
        if "effect_version" in payload:
            try:
                if int(payload.get("effect_version")) != int(effect["version"]):
                    return None
            except (TypeError, ValueError):
                return None
        if "preview_hash" in payload and (
            not str(effect.get("preview_hash") or "")
            or str(payload.get("preview_hash") or "") != str(effect.get("preview_hash") or "")
        ):
            return None

        effect_targets = list(effect.get("targets") or [])
        expected_sig = self._normalized_target_signature(effect_targets)
        task_targets = list(payload.get("targets") or [])
        task_sig = self._normalized_target_signature(task_targets)
        if expected_sig is None or task_sig != expected_sig:
            return None
        mutation_sig: list[tuple[str, str, str, str, str]] = []
        for target_spec in task_targets:
            if (
                not isinstance(target_spec, dict)
                or target_spec.get("type") != "CASH_TARGET_SET"
                or compensation_target_has_sqlite_evidence(target_spec)
            ):
                return None
            mutation_payload = target_spec.get("mutation")
            if not isinstance(mutation_payload, dict):
                return None
            try:
                holding = HoldingTarget.from_payload(mutation_payload).to_holding()
                if CompensationService.serialize_holding(holding) != target_spec.get("target"):
                    return None
                mutation_sig.append((
                    str(holding.account),
                    str(holding.broker),
                    str(holding.asset_id),
                    str(holding.currency).upper(),
                    self._money(holding.quantity),
                ))
            except Exception:
                return None
        mutation_sig.sort()
        if mutation_sig != expected_sig:
            return None

        if handoff_source == "resolve_legacy_applying" or "legacy_audit" in payload:
            if handoff_source not in (None, "resolve_legacy_applying"):
                return None
            legacy_audit = payload.get("legacy_audit")
            if not isinstance(legacy_audit, dict):
                return None
            if legacy_audit.get("decision") != "mark_compensation_pending":
                return None
            audit_observed = legacy_audit.get("observed_targets")
            if not isinstance(audit_observed, list) or not audit_observed:
                return None
            try:
                expected_digest = sha256_json({
                    "contract": "pm.legacy_applying_observed_snapshot.v1",
                    "effect_id": effect["effect_id"],
                    "version": int(effect["version"]),
                    "targets": [
                        {
                            "account": t["account"],
                            "broker": t["broker"],
                            "asset_id": t["asset_id"],
                            "before_balance": t["before_balance"],
                            "target_balance": t["target_balance"],
                            "live_balance": t["live_balance"],
                            "live_exists": t["live_exists"],
                            "live_record_id": t["live_record_id"],
                        }
                        for t in sorted(
                            audit_observed,
                            key=lambda item: (item["account"], item["broker"], item["asset_id"]),
                        )
                    ],
                })
            except (KeyError, TypeError):
                return None
            if str(legacy_audit.get("observed_snapshot_digest") or "") != expected_digest:
                return None
            if legacy_audit.get("before") != effect.get("before"):
                return None
            audit_sig = self._normalized_target_signature(list(legacy_audit.get("targets") or []))
            if audit_sig != expected_sig:
                return None
            return task

        # Legacy Feishu normal confirm-apply failure interrupted after compensation.record
        # and before update_effect(state='compensation_pending').
        if handoff_source == "confirm_apply_failed":
            if (
                "effect_id" not in payload
                or "effect_version" not in payload
                or "preview_hash" not in payload
                or not str(effect.get("preview_hash") or "")
            ):
                return None
        else:
            if not set(payload.keys()).issubset(
                {"targets", "effect_id", "effect_version", "preview_hash", "storage_backend"}
            ):
                return None
        if not self._verify_legacy_confirm_task_befores(effect, task_targets):
            return None
        return task

    @staticmethod
    def _is_sqlite_protocol_effect(effect: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(effect, dict):
            return False
        conf = effect.get("confirmation")
        if not isinstance(conf, dict):
            return False
        return (
            conf.get("storage_backend") == "sqlite"
            or "sqlite_preconditions" in conf
        )

    @staticmethod
    def _is_manual_review_conflict_task(task: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(task, dict):
            return False
        if task.get("operation_type") == _SQLITE_RECOVERY_CONFLICT_OP:
            return True
        payload = task.get("payload")
        return isinstance(payload, dict) and bool(payload.get("manual_resolution_required"))

    @staticmethod
    def _is_sqlite_protocol_compensation_task(task: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(task, dict):
            return False
        return cash_flow_compensation_has_sqlite_evidence(
            task.get("payload"),
            operation_type=task.get("operation_type"),
        )

    @staticmethod
    def _is_unproven_legacy_first_insert_compensation_task(
        task: Optional[Dict[str, Any]],
    ) -> bool:
        if not isinstance(task, dict):
            return False
        return cash_flow_compensation_lacks_backend_provenance(
            task.get("payload"),
            operation_type=task.get("operation_type"),
        )

    def _finalize_compensation_if_resolved(
        self,
        effect: Dict[str, Any],
    ) -> Dict[str, Any]:
        task_id = effect.get("compensation_task_id")
        if not task_id:
            raise RuntimeError("compensation_pending effect lacks task id")
        task = self.compensation.get_task(task_id)
        if (
            self._is_manual_review_conflict_task(task)
            or self._is_sqlite_protocol_compensation_task(task)
            or self._is_unproven_legacy_first_insert_compensation_task(task)
            or self._is_sqlite_protocol_effect(effect)
        ):
            raise RuntimeError(
                f"SQLite recovery conflict task {task_id} requires independent manual "
                "verification and cannot be auto-finalized by audit/retry"
            )
        if not task or task.get("status") != "RESOLVED":
            return effect
        targets = list((task.get("payload") or {}).get("targets") or [])
        for target_spec in targets:
            mutation_payload = target_spec.get("mutation")
            if not isinstance(mutation_payload, dict):
                raise RuntimeError("resolved compensation target is invalid")
            mutation = HoldingTarget.from_payload(mutation_payload)
            target = mutation.to_holding()
            source = {
                "account": target.account,
                "broker": target.broker,
                "currency": target.currency,
            }
            readback = self._fresh_holding(source)
            if (
                readback is None
                or not holding_owned_fields_match(readback, mutation)
            ):
                raise RuntimeError(
                    "resolved compensation fresh readback does not match target"
                )
            self.store.confirm_fingerprint(
                holding_identity=self._identity(
                    target.asset_id,
                    target.account,
                    target.broker,
                ),
                holding_record_id=readback.record_id if readback else None,
                amount=self._money(readback.quantity if readback else 0),
                confirmation_hash=self._holding_hash(readback),
                effect_id=effect["effect_id"],
            )
        return self.store.update_effect(
            effect["effect_id"],
            state="applied",
            fields={"last_error": None},
            event_type="compensation_resolved",
            event_payload={"task_id": task_id},
            expected_states={"compensation_pending"},
        )

    def retry(self, effect_id: str, *, confirm: bool) -> Dict[str, Any]:
        if not confirm:
            raise ValueError("cash-flow effect retry requires confirm=True")
        effect = self.store.get_effect(effect_id)
        if not effect:
            raise KeyError(f"cash-flow effect not found: {effect_id}")
        if effect["state"] != "compensation_pending":
            raise ValueError("effect is not compensation_pending")
        task_id = effect.get("compensation_task_id")
        existing_task = self.compensation.get_task(str(task_id)) if task_id else None
        is_unproven_legacy = self._is_unproven_legacy_first_insert_compensation_task(existing_task)
        if (
            self._is_manual_review_conflict_task(existing_task)
            or self._is_sqlite_protocol_compensation_task(existing_task)
            or is_unproven_legacy
            or self._is_sqlite_protocol_effect(effect)
        ):
            error_msg = (
                f"unproven legacy first-insert compensation task {task_id} lacks backend provenance "
                "and requires manual verification; automatic retry refused without mutating holdings"
                if is_unproven_legacy
                and not self._is_manual_review_conflict_task(existing_task)
                and not self._is_sqlite_protocol_compensation_task(existing_task)
                and not self._is_sqlite_protocol_effect(effect)
                else f"SQLite recovery conflict task {task_id} requires manual verification; "
                "automatic retry refused without mutating holdings"
            )
            self.store.update_effect(
                effect_id,
                fields={"last_error": error_msg},
                event_type="compensation_retry_refused",
                event_payload={"task_id": task_id, "error": error_msg},
                expected_states={"compensation_pending"},
            )
            return {
                "success": False,
                "effect_id": effect_id,
                "error": error_msg,
                "compensation": {
                    "success": False,
                    "task_id": task_id,
                    "supported": False,
                    "error": error_msg,
                },
            }
        result = self.compensation.retry(str(task_id), confirm=True)
        if not result.get("success"):
            self.store.update_effect(
                effect_id,
                fields={"last_error": result.get("error")},
                event_type="compensation_retry_failed",
                event_payload=result,
                expected_states={"compensation_pending"},
            )
            return {"success": False, "effect_id": effect_id, "compensation": result}
        finalized = self._finalize_compensation_if_resolved(
            self.store.get_effect(effect_id) or effect
        )
        self.store.enqueue_receipt(
            receipt_key=f"effect:{effect_id}:compensation_resolved:{task_id}",
            receipt_type="applied",
            effect_id=effect_id,
            payload={
                "effect_id": effect_id,
                "account": effect["account"],
                "state": "applied",
                "compensation_task_id": task_id,
            },
        )
        _, _, _, correction_id = self._current_cash_flow_source(finalized)
        if correction_id:
            self.store.enqueue_receipt(
                receipt_key=f"effect:{effect_id}:source_changed:{correction_id}",
                receipt_type="stale",
                effect_id=effect_id,
                payload={
                    "effect_id": effect_id,
                    "account": effect["account"],
                    "state": "correction_required",
                    "correction_effect_id": correction_id,
                },
            )
            return {
                "success": False,
                "status": "correction_required",
                "effect": finalized,
                "correction_effect_id": correction_id,
                "compensation": result,
            }
        return {"success": True, "effect": finalized, "compensation": result}

    def audit(self, *, account: Optional[str] = None) -> Dict[str, Any]:
        finalized: list[str] = []
        corrections: list[str] = []
        errors: list[Dict[str, str]] = []
        for effect in self.list_effects(account=account, latest_only=True):
            if effect["state"] != "compensation_pending":
                continue
            try:
                updated = self._finalize_compensation_if_resolved(effect)
                if updated["state"] == "applied":
                    finalized.append(effect["effect_id"])
                    _, _, _, correction_id = self._current_cash_flow_source(
                        updated
                    )
                    if correction_id:
                        corrections.append(correction_id)
            except Exception as exc:
                errors.append({
                    "effect_id": effect["effect_id"],
                    "error": str(exc),
                })
        blockers = (
            self._blockers_for_account(account=account, nav_date=bj_today())
            if account
            else [
                effect
                for effect in self.store.list_effects(latest_only=True)
                if effect["state"] in UNRESOLVED_STATES
            ]
        )
        return {
            "success": not errors,
            "account": account,
            "finalized_compensations": finalized,
            "correction_effects": corrections,
            "errors": errors,
            "blocker_count": len(blockers),
            "blockers": blockers,
            "integrity": self.store.integrity_check(),
        }

    def nav_gate(
        self,
        *,
        account: str,
        nav_date: date,
        cash_flow_dataset: Any = None,
    ) -> Dict[str, Any]:
        if cash_flow_dataset is not None:
            if cash_flow_dataset.account != account:
                raise ValueError("cash_flow_dataset account does not match NAV gate")
            if cash_flow_dataset.nav_date != nav_date:
                raise ValueError("cash_flow_dataset nav_date does not match NAV gate")
        scan = self.scan(
            account=account,
            enqueue_receipts=False,
            cash_flow_dataset=cash_flow_dataset,
        )
        blockers = self._blockers_for_account(
            account=account,
            nav_date=nav_date,
        )
        revision = scan["scan_run"]["scan_run_id"]
        return {
            "success": not blockers,
            "account": account,
            "nav_date": nav_date.isoformat(),
            "scan_run_id": revision,
            "effect_store_revision": revision,
            "cash_flow_financial_fingerprint": (
                cash_flow_dataset.financial_fingerprint
                if cash_flow_dataset is not None
                else None
            ),
            "blocker_count": len(blockers),
            "blockers": [
                self._nav_blocker_payload(item, account=account)
                for item in blockers
            ],
        }
