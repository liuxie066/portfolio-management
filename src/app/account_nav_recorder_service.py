"""Single-account NAV recording service."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, Optional

from src import config
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.nav_finality import NavWriteContext
from src.app.nav_payload import format_nav_payload
from src.domain.cash_flow_contracts import CashFlowDatasetRefusal
from src.time_utils import bj_today


def _now_ms() -> int:
    import time

    return int(time.time() * 1000)


def _coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _snapshot_failure(nav_record: Any) -> Optional[Dict[str, Any]]:
    details = getattr(nav_record, "details", None) or {}
    failed = details.get("snapshot_persisted") is False or details.get("snapshot_status") == "failed"
    if not failed:
        return None
    snapshot_error = details.get("snapshot_error") or "holdings_snapshot recovery required"
    return {
        "snapshot_status": details.get("snapshot_status") or "failed",
        "snapshot_persisted": False,
        "snapshot_error": snapshot_error,
        "error": snapshot_error,
        "task_id": details.get("snapshot_task_id"),
        "retry_command": details.get("snapshot_retry_command"),
    }


def _set_run_id(payload: Any, run_id: str) -> Any:
    if isinstance(payload, dict):
        payload.setdefault("run_id", run_id)
    return payload


def _public_holdings_preflight(payload: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    return {
        key: value
        for key, value in payload.items()
        if key != "validated_snapshot"
    }


def _cash_flow_refusal_result(
    refusal: CashFlowDatasetRefusal,
    *,
    account: str,
    nav_date: date,
    run_id: str,
    dry_run: bool,
    confirm: bool,
) -> Dict[str, Any]:
    structured = {
        "code": refusal.reason_code,
        "blockers": [item.as_dict() for item in refusal.blockers],
    }
    if refusal.details:
        structured["details"] = dict(refusal.details)
    return {
        "success": False,
        "error": str(refusal),
        "failure": structured,
        "account": account,
        "date": nav_date.isoformat(),
        "run_id": run_id,
        "dry_run": dry_run,
        "confirm": confirm,
    }


def _nav_error_category(error: Any) -> tuple[str, Optional[str]]:
    """Map internal text to a fixed diagnostic vocabulary; never return input text."""
    if isinstance(error, CashFlowDatasetRefusal):
        return "cash_flow_dataset_blocked", None
    text = str(error)
    market = None
    if "option market" in text or "option close" in text:
        import re
        match = re.search(r"(?:closed:|unavailable:|session:) (US|HK)(?: |$)", text)
        market = match.group(1) if match else None
    for marker, category in (
        ("option market session has not closed", "option_market_session_not_closed"),
        ("option market calendar unavailable", "option_calendar_unavailable"),
        ("no recent option market session", "option_calendar_unavailable"),
        ("stale option FX", "option_fx_stale"),
        ("期权收盘价获取失败", "option_close_unavailable"),
        ("option close", "option_close_unavailable"),
        ("missing snapshot price", "missing_snapshot_price"),
        ("holding snapshot price fields are required", "missing_snapshot_price"),
        ("unpriced", "missing_snapshot_price"),
        ("价格缺失", "missing_snapshot_price"),
        ("holdings preflight", "holdings_preflight_failed"),
    ):
        if marker in text:
            return category, market
    return "unexpected_error", None


def _nav_failure_detail(error: Exception, snapshot: Any) -> Dict[str, Any]:
    final_category, final_market = _nav_error_category(error)
    first_category, first_market = final_category, final_market
    normalized = snapshot.get("normalized_valuation") if isinstance(snapshot, dict) else None
    valuation = snapshot.get("valuation") if isinstance(snapshot, dict) else None
    for warning in getattr(valuation, "warnings", None) or []:
        category, market = _nav_error_category(warning)
        if category != "unexpected_error":
            first_category, first_market = category, market
            break
    return {
        "exception_type": type(error).__name__,
        "first_error_category": first_category,
        "first_error_market": first_market,
        "missing_price_count": sum(1 for row in normalized.rows if not row.is_priced) if normalized is not None else None,
        "final_error_category": final_category,
    }


class AccountNavRecorderService:
    """Sync account cash inputs, build one valuation snapshot, and record NAV."""

    def __init__(
        self,
        *,
        account: str,
        storage: Any,
        portfolio: Any,
        read_service: Any,
        holdings_preflight: Any = None,
        valuation_evidence_store: Any = None,
        calendar: Any = None,
        option_close_now_utc: Any = None,
        option_close_fetcher: Any = None,
    ):
        self.account = account
        self.storage = storage
        self.portfolio = portfolio
        self.option_close_now_utc = option_close_now_utc
        self.option_close_fetcher = option_close_fetcher
        self.calendar = calendar
        self.read_service = read_service
        self.holdings_preflight = holdings_preflight
        self.valuation_evidence_store = valuation_evidence_store

    def _valuation_evidence_store(self) -> Any:
        if self.valuation_evidence_store is None:
            from src.app.nav_valuation_evidence_service import (
                NavValuationEvidenceStore,
            )

            self.valuation_evidence_store = NavValuationEvidenceStore()
        return self.valuation_evidence_store

    def record(
        self,
        *,
        nav_date: Optional[Any] = None,
        price_timeout: int = 30,
        snapshot: Optional[Dict[str, Any]] = None,
        dry_run: bool = True,
        confirm: bool = False,
        overwrite_existing: bool = False,
        use_bulk_persist: bool = False,
        sync_futu_cash_mmf: bool = False,
        sync_futu_dry_run: Optional[bool] = None,
        run_id: Optional[str] = None,
        nav_write_context: Optional[NavWriteContext] = None,
        run_quote_pool: Any = None,
        valuation_ref: Optional[str] = None,
        calendar: Any = None,
        option_close_now_utc: Any = None,
        option_close_fetcher: Any = None,
    ) -> Dict[str, Any]:
        from src.app import FutuBalanceSyncService
        from src.run_id import new_run_id

        today = _coerce_date(nav_date) if nav_date is not None else bj_today()
        resolved_run_id = run_id or new_run_id("daily-report", self.account)

        if (not dry_run) and (not confirm):
            return {
                "success": False,
                "error": "Refuse to write nav_history without confirm=True (safety guard).",
                "account": self.account,
                "date": today.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
            }

        if (
            self.holdings_preflight is not None
            and not dry_run
            and sync_futu_cash_mmf
            and sync_futu_dry_run is True
        ):
            return {
                "success": False,
                "status": "holdings_preflight_failed",
                "error": "formal NAV cannot consume a Futu dry-run projection",
                "account": self.account,
                "date": today.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
            }

        holdings_preflight_result = None
        cash_flow_dataset = None
        loaded_evidence = None
        captured_evidence = None
        stage = "futu_sync"
        try:
            futu_sync_result = None
            project_futu_dry_run = False
            if sync_futu_cash_mmf:
                resolved_sync_futu_dry_run = (
                    True
                    if dry_run
                    else (False if sync_futu_dry_run is None else sync_futu_dry_run)
                )
                sync = FutuBalanceSyncService(self.storage)
                if not resolved_sync_futu_dry_run and self.account in config.get("futu.profiles", {}):
                    futu_sync_result = sync.sync_portfolio(account=self.account, dry_run=False, confirm=confirm)
                else:
                    futu_sync_result = sync.sync_cash_and_mmf(
                        account=self.account,
                        dry_run=resolved_sync_futu_dry_run,
                    )
                if not futu_sync_result.get("success"):
                    return _set_run_id(futu_sync_result, resolved_run_id)
                project_futu_dry_run = bool(resolved_sync_futu_dry_run)

            stage = "holdings_preflight"
            if self.holdings_preflight is not None:
                if snapshot is not None and valuation_ref is None:
                    raise ValueError(
                        "official holdings preflight does not accept a caller snapshot"
                    )
                holdings_preflight_result = self.holdings_preflight.prepare_account(
                    account=self.account,
                    dry_run=dry_run,
                    confirm=confirm,
                    trigger={
                        "mode": "daily_nav_preflight",
                        "account": self.account,
                        "nav_date": today.isoformat(),
                        "run_id": resolved_run_id,
                    },
                    futu_sync_result=futu_sync_result,
                    project_futu_dry_run=project_futu_dry_run,
                )
                if not holdings_preflight_result.get("success"):
                    public_preflight = _public_holdings_preflight(
                        holdings_preflight_result
                    ) or {}
                    failure = dict(public_preflight)
                    failure.update(
                        {
                            "account": self.account,
                            "date": today.isoformat(),
                            "run_id": resolved_run_id,
                            "dry_run": dry_run,
                            "confirm": confirm,
                            "futu_sync_result": futu_sync_result,
                            "holdings_preflight": public_preflight,
                            "stage": "holdings_preflight",
                            "failure": {
                                "exception_type": None,
                                "first_error_category": "holdings_preflight_failed",
                                "first_error_market": None,
                                "missing_price_count": None,
                                "final_error_category": "holdings_preflight_failed",
                            },
                        }
                    )
                    return failure

            stage = "valuation_replay"
            if valuation_ref is not None:
                if snapshot is not None:
                    raise ValueError("NAV valuation replay does not accept caller snapshot")
                if self.holdings_preflight is None or holdings_preflight_result is None:
                    raise PermissionError(
                        "NAV valuation replay requires official holdings preflight"
                    )
                loaded_evidence = self._valuation_evidence_store().load(
                    valuation_ref,
                    expected_account=self.account,
                    expected_nav_date=today,
                )
                artifact = loaded_evidence["artifact"]
                validated = holdings_preflight_result["validated_snapshot"]
                historical_receipt_replay = artifact.get("preparation") in {
                    "historical_receipt_recovery", "futu_scheduled_capture",
                }
                if (
                    validated.normalized_holdings_digest
                    != artifact.get("holdings_digest")
                    and not historical_receipt_replay
                ):
                    raise ValueError(
                        "NAV valuation replay holdings digest mismatch"
                    )
                evidence_holdings_provenance = dict(
                    loaded_evidence["normalized_valuation"]
                    .canonical_payload()
                    .get("holdings_provenance")
                    or {}
                )
                t_snapshot = _now_ms()
                snapshot = self.read_service.build_snapshot_from_normalized(
                    normalized_valuation=loaded_evidence["normalized_valuation"],
                    snapshot_time=str(artifact.get("snapshot_time") or ""),
                    holdings_snapshot=(
                        evidence_holdings_provenance
                        if historical_receipt_replay
                        else validated.provenance()
                    ),
                )
                snapshot_ms = _now_ms() - t_snapshot
            elif snapshot is None:
                stage = "valuation_snapshot"
                t_snapshot = _now_ms()
                snapshot_kwargs = {"price_timeout_seconds": price_timeout}
                for key, value in {
                    "calendar": calendar if calendar is not None else self.calendar,
                    "option_close_now_utc": option_close_now_utc if option_close_now_utc is not None else self.option_close_now_utc,
                    "option_close_fetcher": option_close_fetcher if option_close_fetcher is not None else self.option_close_fetcher,
                }.items():
                    if value is not None:
                        snapshot_kwargs[key] = value
                if run_quote_pool is not None:
                    snapshot_kwargs["run_quote_pool"] = run_quote_pool
                if holdings_preflight_result is not None:
                    validated = holdings_preflight_result["validated_snapshot"]
                    snapshot_kwargs.update(
                        {
                            "holdings": validated.to_valuation_holdings(),
                            "holdings_provenance": validated.provenance(),
                            "holdings_warnings": list(validated.warnings),
                        }
                    )
                if self.account in config.get("futu.profiles", {}) and holdings_preflight_result is not None:
                    if not dry_run:
                        evidence = FutuSyncEvidenceStore().require_nav_capture(
                            self.account, today, snapshot_kwargs["holdings"],
                        )
                        snapshot_kwargs["valuation_fx"] = evidence["fx"]["rates"]
                        snapshot_kwargs["holdings_provenance"] = {
                            **snapshot_kwargs["holdings_provenance"],
                            "futu_capture": evidence,
                        }
                    snapshot_kwargs["option_nav_date"] = today
                snapshot = self.read_service.build_snapshot(**snapshot_kwargs)
                snapshot_ms = _now_ms() - t_snapshot
            else:
                snapshot_ms = 0
            snapshot["run_id"] = resolved_run_id
            stage = "cash_flow_dataset"
            cash_flow_dataset = self.portfolio.build_cash_flow_dataset(
                account=self.account,
                nav_date=today,
                run_id=resolved_run_id,
            )
            if loaded_evidence is not None:
                artifact = loaded_evidence["artifact"]
                if (
                    cash_flow_dataset.financial_fingerprint
                    != artifact.get("cash_flow_financial_fingerprint")
                ):
                    raise ValueError(
                        "NAV valuation replay cash-flow fingerprint mismatch"
                    )
            resolved_context = nav_write_context or NavWriteContext(
                status="manual",
                writer="nav-record",
                write_reason="manual_nav_record",
                nav_date=today,
                run_id=resolved_run_id,
            )
            if loaded_evidence is not None:
                artifact = loaded_evidence["artifact"]
                replay_provenance = {
                    "mode": "valuation_evidence_replay",
                    "valuation_ref": str(valuation_ref),
                    "source_run_id": artifact["source_run_id"],
                    "valuation_digest": artifact["valuation_digest"],
                    "source_effect_store_revision": artifact[
                        "source_effect_store_revision"
                    ],
                    "replay_effect_store_revision": (
                        cash_flow_dataset.effect_store_revision
                    ),
                }
                if artifact.get("preparation") == "historical_receipt_recovery":
                    replay_provenance.update(
                        {
                            "source_receipt_key": artifact[
                                "source_receipt_key"
                            ],
                            "historical_holdings_digest": artifact[
                                "holdings_digest"
                            ],
                            "fresh_holdings_digest": (
                                holdings_preflight_result[
                                    "validated_snapshot"
                                ].normalized_holdings_digest
                            ),
                        }
                    )
                resolved_context = resolved_context.with_provenance(
                    replay_provenance
                )
            resolved_context = resolved_context.with_runtime(
                valuation_as_of=snapshot.get("snapshot_time"),
                run_id=resolved_run_id,
            )
            from src.domain.snapshot_contracts import (
                NormalizedValuationSnapshot,
                SnapshotWriteAuthority,
            )

            normalized_valuation = snapshot.get("normalized_valuation")
            if not isinstance(
                normalized_valuation,
                NormalizedValuationSnapshot,
            ):
                raise ValueError(
                    "official NAV recording requires normalized_valuation"
                )
            futu_capture = (getattr(snapshot["valuation"], "holdings_provenance", None) or {}).get("futu_capture")
            if not dry_run and loaded_evidence is None and futu_capture and cash_flow_dataset is not None:
                store = self._valuation_evidence_store()
                captured_evidence = store.save(store.prepare(
                    account=self.account,
                    nav_date=today,
                    source_run_id=resolved_run_id,
                    snapshot_time=snapshot["snapshot_time"],
                    holdings_digest=holdings_preflight_result["validated_snapshot"].normalized_holdings_digest,
                    cash_flow_financial_fingerprint=cash_flow_dataset.financial_fingerprint,
                    source_effect_store_revision=cash_flow_dataset.effect_store_revision,
                    normalized_valuation=normalized_valuation,
                    preparation="futu_scheduled_capture",
                ))
            stage = "snapshot_authority"
            snapshot_write_authority = SnapshotWriteAuthority(
                account=self.account,
                as_of=today.isoformat(),
                run_id=resolved_run_id,
                issuer=resolved_context.writer,
                overwrite_existing=overwrite_existing,
                confirmed=confirm,
                target_digest=normalized_valuation.target_digest(
                    as_of=today.isoformat()
                ),
            )

            stage = "record_nav"
            t_record_nav = _now_ms()
            nav_record = self.portfolio.record_nav(
                self.account,
                valuation=snapshot["valuation"],
                nav_date=today,
                persist=True,
                overwrite_existing=overwrite_existing,
                dry_run=dry_run,
                use_bulk_persist=use_bulk_persist,
                run_id=resolved_run_id,
                nav_write_context=resolved_context,
                cash_flow_dataset=cash_flow_dataset,
                normalized_valuation=normalized_valuation,
                snapshot_write_authority=snapshot_write_authority,
            )
            nav_payload = format_nav_payload(nav_record)
            nav_result = {
                "success": True,
                "status": "dry_run" if dry_run else "recorded",
                **nav_payload,
                "date": today.isoformat(),
                "run_id": resolved_run_id,
                "message": (
                    f"已演练 {today} 净值写入: {nav_record.nav:.4f}"
                    if dry_run
                    else f"已记录 {today} 净值: {nav_record.nav:.4f}"
                ),
                "snapshot_time": snapshot.get("snapshot_time"),
                "dry_run": dry_run,
            }
            snapshot_details = dict(nav_record.details or {})
            for key in (
                "snapshot_status",
                "snapshot_persisted",
                "snapshot_preview",
                "snapshot_plan_digest",
            ):
                if key in snapshot_details:
                    nav_result[key] = snapshot_details[key]
            holdings_snapshot = dict(snapshot.get("holdings_snapshot") or {})
            if holdings_snapshot:
                nav_result["holdings_snapshot"] = holdings_snapshot
                nav_result["holdings_digest"] = holdings_snapshot.get(
                    "normalized_holdings_digest"
                )
            warnings = getattr(snapshot["valuation"], "warnings", None)
            if warnings:
                nav_result["warnings"] = warnings

            failure = None if dry_run else _snapshot_failure(nav_record)
            if failure:
                nav_result.update(failure)
                nav_result["success"] = False
                nav_result["status"] = "failed" if dry_run else "partial"
                nav_result["error"] = failure["snapshot_error"]
                nav_result["message"] = (
                    f"净值已演练，但 holdings_snapshot 写入校验失败: {failure['snapshot_error']}"
                    if dry_run
                    else f"净值已写入，但 holdings_snapshot 写入失败: {failure['snapshot_error']}"
                )
            record_nav_ms = _now_ms() - t_record_nav

            return {
                "success": bool(nav_result.get("success")),
                "status": nav_result.get("status") or ("recorded" if not dry_run else "dry_run"),
                "account": self.account,
                "run_id": resolved_run_id,
                "date": today.isoformat(),
                "snapshot": snapshot,
                "nav_record": nav_record,
                "nav_result": nav_result,
                "stage_timings": {
                    "snapshot_ms": snapshot_ms,
                    "record_nav_ms": record_nav_ms,
                },
                "futu_sync_result": futu_sync_result,
                "holdings_preflight": (
                    _public_holdings_preflight(holdings_preflight_result)
                ),
                "holdings_snapshot": holdings_snapshot,
                "cash_flow_dataset": cash_flow_dataset.details(),
            }
        except CashFlowDatasetRefusal as exc:
            failure = _cash_flow_refusal_result(
                exc,
                account=self.account,
                nav_date=today,
                run_id=resolved_run_id,
                dry_run=dry_run,
                confirm=confirm,
            )
            failure["stage"] = stage
            failure["status"] = "failed"
            failure["failure"].update(_nav_failure_detail(exc, snapshot))
            public_preflight = _public_holdings_preflight(
                holdings_preflight_result
            )
            if public_preflight is not None:
                failure["holdings_preflight"] = public_preflight
            capture_reasons = {
                "CASH_FLOW_DATASET_BLOCKED",
                "CASH_FLOW_EFFECT_GATE_INCOMPLETE",
            }
            writer = getattr(nav_write_context, "writer", None)
            normalized = (
                snapshot.get("normalized_valuation")
                if isinstance(snapshot, dict)
                else None
            )
            if (
                valuation_ref is None
                and not dry_run
                and confirm
                and writer == "daily-nav-job"
                and exc.reason_code in capture_reasons
                and normalized is not None
                and cash_flow_dataset is not None
                and cash_flow_dataset.account == self.account
                and cash_flow_dataset.nav_date == today
                and cash_flow_dataset.run_id == resolved_run_id
                and str(cash_flow_dataset.financial_fingerprint or "").strip()
                and str(cash_flow_dataset.effect_store_revision or "").strip()
            ):
                try:
                    validated = holdings_preflight_result["validated_snapshot"]
                    prepared = self._valuation_evidence_store().prepare(
                        account=self.account,
                        nav_date=today,
                        source_run_id=resolved_run_id,
                        snapshot_time=str(snapshot.get("snapshot_time") or ""),
                        holdings_digest=validated.normalized_holdings_digest,
                        cash_flow_financial_fingerprint=(
                            cash_flow_dataset.financial_fingerprint
                        ),
                        source_effect_store_revision=(
                            cash_flow_dataset.effect_store_revision
                        ),
                        normalized_valuation=normalized,
                        preparation="cash_flow_gate_failure",
                    )
                    saved = self._valuation_evidence_store().save(prepared)
                    failure["valuation_ref"] = saved["valuation_ref"]
                    failure["valuation_evidence_digest"] = saved[
                        "artifact_digest"
                    ]
                except Exception as evidence_exc:
                    failure["valuation_evidence_error"] = (
                        str(evidence_exc) or evidence_exc.__class__.__name__
                    )
            return failure
        except Exception as e:
            failure = {
                "stage": stage,
                "failure": _nav_failure_detail(e, snapshot),
                "success": False,
                "error": str(e),
                **({"valuation_ref": captured_evidence["valuation_ref"]} if captured_evidence else {}),
                "account": self.account,
                "date": today.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
            }
            public_preflight = _public_holdings_preflight(
                holdings_preflight_result
            )
            if public_preflight is not None:
                failure["holdings_preflight"] = public_preflight
            return failure

    def record_closed(
        self,
        *,
        nav_date: Optional[Any] = None,
        total_value: Any = None,
        cash_value: Any = None,
        stock_value: Any = None,
        overwrite_existing: bool = False,
        dry_run: bool = True,
        confirm: bool = False,
        run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record the compatibility CLOSED target through the official dataset path."""

        from src.run_id import new_run_id

        today = _coerce_date(nav_date) if nav_date is not None else bj_today()
        resolved_run_id = run_id or new_run_id("close-nav", self.account)
        if (not dry_run) and (not confirm):
            return {
                "success": False,
                "error": "Refuse to write nav_history without confirm=True (safety guard).",
                "account": self.account,
                "date": today.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
            }
        try:
            missing_components = [
                field
                for field, value in (
                    ("total_value", total_value),
                    ("cash_value", cash_value),
                    ("stock_value", stock_value),
                )
                if value is None
            ]
            if missing_components:
                raise ValueError(
                    "CLOSED NAV requires explicit observed components: "
                    + ", ".join(missing_components)
                )

            cash_flow_dataset = self.portfolio.build_cash_flow_dataset(
                account=self.account,
                nav_date=today,
                run_id=resolved_run_id,
            )
            from src.domain.nav_calculator import ClosedNavTarget
            from src.domain.snapshot_contracts import (
                NormalizedValuationSnapshot,
                SnapshotWriteAuthority,
            )

            closed_target = ClosedNavTarget.build(
                total_value=total_value,
                cash_value=cash_value,
                non_cash_value=stock_value,
            )
            normalized_valuation = NormalizedValuationSnapshot.from_closed_input(
                closed_target,
                account=self.account,
                source_provenance={"run_id": resolved_run_id},
            )
            snapshot_write_authority = SnapshotWriteAuthority(
                account=self.account,
                as_of=today.isoformat(),
                run_id=resolved_run_id,
                issuer="close-nav",
                overwrite_existing=overwrite_existing,
                confirmed=confirm,
                target_digest=normalized_valuation.target_digest(
                    as_of=today.isoformat()
                ),
            )
            nav_record = self.portfolio.record_closed_nav(
                account=self.account,
                nav_date=today,
                total_value=total_value,
                cash_value=cash_value,
                stock_value=stock_value,
                cash_flow_dataset=cash_flow_dataset,
                run_id=resolved_run_id,
                overwrite_existing=overwrite_existing,
                dry_run=dry_run,
                nav_write_context=NavWriteContext(
                    status="closed",
                    writer="close-nav",
                    write_reason="account_closed",
                    nav_date=today,
                    run_id=resolved_run_id,
                ),
                normalized_valuation=normalized_valuation,
                snapshot_write_authority=snapshot_write_authority,
            )
            result = {
                "success": True,
                "dry_run": dry_run,
                "account": self.account,
                "date": today.isoformat(),
                "run_id": resolved_run_id,
                "nav": nav_record.nav,
                "shares": nav_record.shares,
                "total_value": nav_record.total_value,
                "cash_flow_dataset": cash_flow_dataset.details(),
                "message": (
                    f"已演练 {today} 清仓净值点（CLOSED）"
                    if dry_run
                    else f"已记录 {today} 清仓净值点（CLOSED）：shares=0, nav=1.0"
                ),
            }
            failure = None if dry_run else _snapshot_failure(nav_record)
            if failure:
                result.update(failure)
                result["success"] = False
                result["status"] = "partial"
                result["message"] = (
                    "CLOSED NAV 已写入，但 holdings_snapshot exact-set "
                    f"尚未完成: {failure['snapshot_error']}"
                )
            return result
        except CashFlowDatasetRefusal as exc:
            return _cash_flow_refusal_result(
                exc,
                account=self.account,
                nav_date=today,
                run_id=resolved_run_id,
                dry_run=dry_run,
                confirm=confirm,
            )
        except Exception as exc:
            return {
                "success": False,
                "error": str(exc),
                "account": self.account,
                "date": today.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
            }
