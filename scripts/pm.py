#!/usr/bin/env python3
"""portfolio-management CLI for service-first workflows.

Design goals:
- Provide a few common read-only commands.
- Prefer the local HTTP service, with direct application fallback.
- Fast defaults (no writes; avoid slow realtime price fetch unless asked).
- Human-readable by default; `--json` for automation.

Usage examples:
  . .venv/bin/activate
  ./pm daily --json
  ./pm daily --write --confirm
  python scripts/pm.py cash
  python scripts/pm.py cash --account alice
  python scripts/pm.py futu sync --account alice --json
  python scripts/pm.py accounts
  python scripts/pm.py overview --accounts alice,bob --json
  python scripts/pm.py holdings
  python scripts/pm.py holdings --include-price --timeout 25
  python scripts/pm.py nav
  python scripts/pm.py nav record --write --confirm
  python scripts/pm.py cash-flow reconcile --account alice
  python scripts/pm.py cash-flow reconcile --account alice --apply --confirm
  python scripts/pm.py positions distribution --json
  python scripts/pm.py report daily --preview
  python scripts/pm.py report daily --preview --timeout 25 --json

Safety:
- Write paths default to dry-run and require explicit confirmation.
- `report` is preview-only. Official daily data/HTML publishing must use
  `scripts/publish_daily_report.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import math
import os
import json
import sys
import tempfile
import threading
from datetime import date
from pathlib import Path
from uuid import uuid4

# Ensure repo root is on sys.path for direct local imports.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _call_backend(args, call):
    if bool(getattr(args, "debug_internal", False)):
        return call()
    with open(os.devnull, "w") as devnull, contextlib.redirect_stdout(devnull):
        return call()


def _exit_code(payload) -> int:
    if isinstance(payload, int):
        return payload
    if isinstance(payload, dict) and payload.get("success") is False:
        return 1
    return 0


def _dump(obj, as_json: bool):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
    else:
        # simple human-readable
        if isinstance(obj, dict):
            print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
        else:
            print(obj)


def _money(value) -> str:
    try:
        number = float(value)
        return f"¥{number:,.2f}" if math.isfinite(number) else "—"
    except (TypeError, ValueError):
        return "—"


def _pct(value) -> str:
    try:
        number = float(value)
        return f"{number:.2%}" if math.isfinite(number) else "—"
    except (TypeError, ValueError):
        return "—"


def _print_distribution(payload):
    if not isinstance(payload, dict):
        print(payload)
        return
    if payload.get("success") is False:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return

    if payload.get("by_asset") is not None:
        _print_asset_distribution(payload)
        return

    print(f"Total value: {_money(payload.get('total_value'))}")

    sections = (
        ("By type", "by_type", "type"),
        ("By broker", "by_broker", "broker"),
        ("By currency", "by_currency", "currency"),
    )
    for title, key, label_key in sections:
        rows = payload.get(key) or []
        if not rows:
            continue
        print(f"\n{title}")
        for row in rows:
            label = row.get(label_key) or "unknown"
            print(f"  {label}: {_money(row.get('value'))} ({_pct(row.get('ratio'))})")


def _qty(value) -> str:
    try:
        number = float(value)
        return f"{number:,.4f}" if math.isfinite(number) else "—"
    except (TypeError, ValueError):
        return "—"


def _print_asset_distribution(payload):
    rows = payload.get("by_asset") or []
    if not rows:
        print("No asset positions found.")
        return

    include_value = "total_value" in payload
    if include_value:
        print(f"Total value: {_money(payload.get('total_value'))}")

    accounts = payload.get("accounts") or []
    if accounts:
        print(f"Accounts: {', '.join(str(a) for a in accounts)}")

    print("")
    for row in rows:
        code = row.get("code") or "unknown"
        name = row.get("name") or code
        asset_type = row.get("normalized_type") or row.get("type") or "unknown"
        line = f"{code} ({name}) [{asset_type}] qty={_qty(row.get('quantity'))}"
        if include_value:
            line += f" value={_money(row.get('value'))} ({_pct(row.get('ratio'))})"
        else:
            line += f" ({_pct(row.get('quantity_ratio'))})"
        print(line)

        breakdown = row.get("breakdown") or []
        for item in breakdown:
            account = item.get("account") or "default"
            broker = item.get("broker") or "-"
            detail = f"    {account}/{broker}: qty={_qty(item.get('quantity'))}"
            if include_value and "value" in item:
                detail += f" value={_money(item.get('value'))}"
            print(detail)


def _print_daily(payload):
    if not isinstance(payload, dict):
        print(payload)
        return
    if payload.get("success") is False:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return

    account = payload.get("account") or "default"
    nav = payload.get("nav") or {}
    print(f"Daily NAV [{account}]")
    print(f"  date: {nav.get('date')}")
    print(f"  mode: {'dry-run' if nav.get('dry_run') else 'write'}")
    print(f"  nav: {nav.get('nav')}")
    print(f"  shares: {nav.get('shares')}")
    print(f"  total value: {_money(nav.get('total_value'))}")

    distribution = payload.get("distribution") or {}
    if distribution:
        print("")
        _print_distribution(distribution)


def _print_cash_flow_reconcile(payload):
    if not isinstance(payload, dict):
        print(payload)
        return
    if payload.get("success") is False:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return

    account = payload.get("account") or "all"
    mode = "dry-run" if payload.get("dry_run") else "apply"
    print(f"Cash flow reconcile [{account}]")
    print(f"  mode: {mode}")
    print(f"  scanned: {payload.get('scanned', 0)}")
    print(f"  changes: {payload.get('change_count', 0)}")
    print(f"  updated: {payload.get('updated_count', 0)}")
    if payload.get("error_count"):
        print(f"  errors: {payload.get('error_count')}")

    for row in payload.get("rows") or []:
        if row.get("status") not in {"pending", "error"}:
            continue
        label = row.get("record_id") or "(no record id)"
        if row.get("status") == "error":
            print(f"  - {label}: error: {row.get('error')}")
            continue
        fields = ", ".join(sorted((row.get("updates") or {}).keys()))
        print(f"  - {label}: fill {fields}")


def _emit_distribution(payload, as_json: bool):
    if as_json:
        _dump(payload, True)
    else:
        _print_distribution(payload)


def _emit_daily(payload, as_json: bool):
    if as_json:
        _dump(payload, True)
    else:
        _print_daily(payload)


def _emit_cash_flow_reconcile(payload, as_json: bool):
    if as_json:
        _dump(payload, True)
    else:
        _print_cash_flow_reconcile(payload)


def _print_daily_job(payload):
    if not isinstance(payload, dict):
        print(payload)
        return
    if payload.get("success") is False:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return

    print(f"Daily NAV job [{payload.get('date')}]")
    print(f"  status: {payload.get('status')}")
    print(f"  mode: {'dry-run' if payload.get('dry_run') else 'write'}")
    summary = payload.get("summary") or {}
    if summary:
        print(f"  summary: {json.dumps(summary, ensure_ascii=False, default=str)}")
    for item in payload.get("items") or []:
        account = item.get("account") or "default"
        status = item.get("status") or ("ok" if item.get("success") else "failed")
        nav_result = item.get("nav_result") if isinstance(item.get("nav_result"), dict) else item
        nav = nav_result.get("nav") if isinstance(nav_result, dict) else None
        suffix = f", nav={nav}" if nav is not None else ""
        print(f"  - {account}: {status}{suffix}")


def _service_or_fallback(args, service_call, fallback_call, *, allow_fallback):
    if not bool(getattr(args, "no_service", False)):
        from src.service.client import (
            PortfolioServiceClient,
            PortfolioServiceOutcomeUnknown,
            PortfolioServiceUnavailable,
        )

        try:
            client = PortfolioServiceClient(
                base_url=getattr(args, "service_url", None),
                timeout=float(getattr(args, "service_timeout", 0.5)),
            )
            return _call_backend(args, lambda: service_call(client))
        except PortfolioServiceUnavailable as exc:
            if not allow_fallback:
                raise PortfolioServiceOutcomeUnknown(
                    "local service write outcome is unknown: the request may already have executed; "
                    "direct fallback was not attempted. Do not blindly retry; inspect state first, "
                    "or use --no-service only when intentionally bypassing the service."
                ) from exc
            if bool(getattr(args, "require_service", False)):
                raise SystemExit("local service is unavailable and --require-service was set")
    return _call_backend(args, fallback_call)


def _default_account(account):
    if account:
        return account
    from src import config

    return config.get_account()


def _daily_parts_from_bundle(bundle):
    if not isinstance(bundle, dict):
        nav = {"success": False, "error": "invalid daily bundle response"}
        distribution = {"success": False, "error": "daily bundle did not return a distribution"}
        return nav, distribution

    if bundle.get("success") is False:
        distribution = {"success": False, "error": "skipped because daily bundle failed"}
        return bundle, distribution

    nav = bundle.get("nav_result") or bundle.get("nav")
    if not isinstance(nav, dict):
        nav = {"success": False, "error": "daily bundle missing nav_result"}

    distribution = bundle.get("distribution")
    if not isinstance(distribution, dict):
        report_distribution = (bundle.get("report") or {}).get("distribution")
        if isinstance(report_distribution, dict):
            distribution = report_distribution
        elif isinstance(report_distribution, list):
            distribution = {
                "success": True,
                "total_value": nav.get("total_value"),
                "by_type": report_distribution,
            }
        else:
            distribution = {"success": False, "error": "daily bundle missing distribution"}

    return nav, distribution


def cmd_holdings(args):
    def via_service(client):
        return client.get_holdings(
            account=_default_account(args.account),
            include_price=bool(args.include_price),
        )

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().get_holdings(include_price=bool(args.include_price), account=args.account)

    res = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    _dump(res, args.json)
    return res


def cmd_holdings_reconcile(args):
    """Fresh holdings validation with separately confirmed workflow actions."""

    from src.app.holdings_reconciliation_service import HoldingsReconciliationService
    from src.app.holdings_workflow_service import HoldingsWorkflowService, operator_context
    from src.service.application import PortfolioService

    notify = bool(getattr(args, "notify", False))
    apply = bool(getattr(args, "apply", False))
    if (notify or apply) and not bool(getattr(args, "confirm", False)):
        raise SystemExit("holdings workflow mutation requires --confirm")
    record_id = getattr(args, "record_id", None)
    account = getattr(args, "account", None)
    if apply and not record_id:
        raise SystemExit("holdings apply requires exactly one --record-id")
    if apply and account:
        raise SystemExit("holdings apply does not support account or all-record scope")
    application = PortfolioService()
    reconciliation = HoldingsReconciliationService(storage=application.storage)
    workflow = (
        HoldingsWorkflowService(
            storage=application.storage,
            reconciliation=reconciliation,
        )
        if notify or apply
        else None
    )
    result = _call_backend(
        args,
        lambda: (
            workflow.apply_missing(
                record_id=record_id,
                confirmed_operator=operator_context(command_mode="holdings_reconcile_apply"),
            )
            if apply
            else workflow.notify(
                account=account,
                record_id=record_id,
                trigger={"mode": "manual_notify"},
            )
            if notify
            else reconciliation.reconcile(account=account, record_id=record_id)
        ),
    )
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_cases(args):
    from src.app.holdings_workflow_service import HoldingsWorkflowService
    from src.service.application import PortfolioService

    workflow = HoldingsWorkflowService(storage=PortfolioService().storage)
    case_key = getattr(args, "case_key", None)
    result = (
        workflow.show_case(case_key)
        if case_key
        else workflow.list_cases(
            account=getattr(args, "account", None),
            state=getattr(args, "state", None),
        )
    )
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_resolve(args):
    if not bool(args.confirm):
        raise SystemExit("holdings resolve requires --confirm")
    from src.app.holdings_workflow_service import HoldingsWorkflowService, operator_context
    from src.service.application import PortfolioService

    result = HoldingsWorkflowService(storage=PortfolioService().storage).resolve(
        case_key=args.case_key,
        decision=args.decision,
        reason=args.reason,
        confirmed_operator=operator_context(command_mode="holdings_resolve"),
    )
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_recover(args):
    if not bool(args.confirm):
        raise SystemExit("holdings recover requires --confirm")
    from src.app.holdings_workflow_service import HoldingsWorkflowService, operator_context
    from src.service.application import PortfolioService

    result = HoldingsWorkflowService(storage=PortfolioService().storage).recover(
        case_key=args.case_key,
        confirmed_operator=operator_context(command_mode="holdings_recover"),
    )
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_events_status(args):
    from src import config
    from src.app.holdings_event_service import HoldingsEventTarget
    from src.app.operation_state_store import OperationStateStore
    from src.configuration.feishu_credentials import FeishuCredentialConfigError
    from src.feishu.holdings_event_adapter import FeishuHoldingsEventAdapter
    from src.storage import require_feishu_backend

    require_feishu_backend("holdings event listener")

    target = None
    target_error = None
    try:
        target = HoldingsEventTarget.from_config()
    except FeishuCredentialConfigError as exc:
        target_error = exc.code
    except ValueError as exc:
        target_error = str(exc)
    sdk_available = FeishuHoldingsEventAdapter.sdk_available()
    credential_issues = []

    def role_value_configured(key, role_issues):
        try:
            return bool(str(config.get(key) or "").strip())
        except FeishuCredentialConfigError as exc:
            if exc.as_issue() not in credential_issues:
                credential_issues.append(exc.as_issue())
            if exc.as_issue() not in role_issues:
                role_issues.append(exc.as_issue())
            return False

    listener_issues = []
    listener_app_id_configured = role_value_configured(
        "feishu.listener.app_id", listener_issues
    )
    listener_app_secret_configured = role_value_configured(
        "feishu.listener.app_secret", listener_issues
    )
    agent_issues = []
    agent_app_id_configured = role_value_configured(
        "feishu.agent.app_id", agent_issues
    )
    agent_app_secret_configured = role_value_configured(
        "feishu.agent.app_secret", agent_issues
    )
    listener_ready = bool(
        listener_app_id_configured and listener_app_secret_configured
    )
    agent_ready = bool(agent_app_id_configured and agent_app_secret_configured)
    result = {
        "success": bool(
            target_error is None
            and target
            and not credential_issues
            and sdk_available
            and listener_ready
            and agent_ready
        ),
        "read_only": True,
        "target": target.as_dict() if target else None,
        "target_status": {
            "valid": target_error is None,
            "error": target_error,
        },
        "credentials": {
            "listener_ingress": {
                "role": "listener",
                "ready": listener_ready,
                "app_id_configured": listener_app_id_configured,
                "app_secret_configured": listener_app_secret_configured,
                "issues": listener_issues,
            },
            "agent_worker": {
                "role": "agent",
                "ready": agent_ready,
                "app_id_configured": agent_app_id_configured,
                "app_secret_configured": agent_app_secret_configured,
                "issues": agent_issues,
            },
            "issues": credential_issues,
        },
        "sdk_available": sdk_available,
        "local_inbox": OperationStateStore.inspect_holding_event_status(),
        "remote_subscription_verified": False,
        "listener_connection_verified": False,
        "note": "local/config status only; no Feishu request was made",
    }
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_events_subscribe(args):
    from src.storage import require_feishu_backend

    require_feishu_backend("holdings event listener")
    if not bool(args.confirm):
        raise SystemExit("holdings events subscribe requires --confirm")
    from src.feishu.holdings_event_adapter import FeishuHoldingsEventAdapter

    result = FeishuHoldingsEventAdapter().subscribe()
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_changes(args):
    from src.storage import require_feishu_backend

    require_feishu_backend("holdings change monitor")
    from src.app.holding_change_monitor_service import HoldingChangeMonitorService
    from src.service.application import PortfolioService

    operation = args.changes_cmd
    monitor = HoldingChangeMonitorService(
        storage=None if operation == "status" else PortfolioService().storage,
    )
    if operation == "status":
        result = monitor.status()
    elif operation == "init":
        result = monitor.initialize(apply=args.apply, confirm=args.confirm, rebuild=args.rebuild)
    else:
        result = monitor.scan(apply=args.apply, confirm=args.confirm)
    _dump(result, bool(getattr(args, "json", False)))
    return result


def _holding_monitor_worker(storage, store, stop_event, *, target=None):
    from src.app.holding_change_monitor_service import HoldingChangeMonitorService, MonitorSettings

    settings = MonitorSettings.from_config()
    if not settings.enabled:
        return None
    monitor = HoldingChangeMonitorService(storage=storage, store=store, settings=settings, target=target)
    worker = threading.Thread(
        target=monitor.run_worker_loop, kwargs={"stop_event": stop_event},
        name="holdings-change-monitor", daemon=False,
    )
    worker.start()
    return worker


def cmd_holdings_events_listen(args):
    from src.storage import require_feishu_backend

    require_feishu_backend("holdings event listener")
    if not bool(args.confirm):
        raise SystemExit("holdings events listen requires --confirm")
    from src.app.holding_event_inbox_service import HoldingEventInboxService
    from src.feishu.holdings_event_adapter import FeishuHoldingsEventAdapter
    from src.service.application import PortfolioService

    inbox = HoldingEventInboxService(storage=PortfolioService().storage)
    adapter = FeishuHoldingsEventAdapter(target=inbox.target)
    stop_event = threading.Event()
    worker = threading.Thread(
        target=inbox.run_worker_loop,
        kwargs={
            "stop_event": stop_event,
            "poll_seconds": float(args.poll_seconds),
            "limit": int(args.limit),
        },
        name="holdings-event-worker",
        daemon=True,
    )
    worker.start()
    monitor_worker = _holding_monitor_worker(
        inbox.storage, inbox.store, stop_event,
        target=(inbox.target.file_token, inbox.target.table_id),
    )
    try:
        adapter.start(inbox.accept)
    finally:
        stop_event.set()
        worker.join(timeout=10)
        if monitor_worker is not None:
            monitor_worker.join()
    return {"success": True, "status": "stopped"}


def _combined_event_targets():
    from src.app.cash_flow_event_service import CashFlowEventTarget
    from src.app.holdings_event_service import HoldingsEventTarget
    from src.feishu.bitable_event_adapter import validate_bitable_targets

    return validate_bitable_targets(
        (HoldingsEventTarget.from_config(), CashFlowEventTarget.from_config())
    )


def cmd_events_status(args):
    from src.storage import require_feishu_backend

    require_feishu_backend("feishu bitable event listener")
    from src import config
    from src.app.cash_flow_event_service import CashFlowEventTarget
    from src.app.holdings_event_service import HoldingsEventTarget
    from src.app.operation_state_store import OperationStateStore
    from src.configuration.feishu_credentials import FeishuCredentialConfigError
    from src.feishu.bitable_event_adapter import (
        FeishuBitableEventAdapter,
        validate_bitable_targets,
    )

    targets = []
    registry_error = None
    try:
        targets = [
            HoldingsEventTarget.from_config(),
            CashFlowEventTarget.from_config(),
        ]
        validate_bitable_targets(targets)
    except Exception as exc:
        registry_error = str(exc) or exc.__class__.__name__
    sdk_available = FeishuBitableEventAdapter.sdk_available()
    credential_issues = []

    def role_value_configured(key, role_issues):
        try:
            return bool(str(config.get(key) or "").strip())
        except FeishuCredentialConfigError as exc:
            if exc.as_issue() not in credential_issues:
                credential_issues.append(exc.as_issue())
            if exc.as_issue() not in role_issues:
                role_issues.append(exc.as_issue())
            return False

    listener_issues = []
    listener_app_id_configured = role_value_configured(
        "feishu.listener.app_id", listener_issues
    )
    listener_app_secret_configured = role_value_configured(
        "feishu.listener.app_secret", listener_issues
    )
    agent_issues = []
    agent_app_id_configured = role_value_configured(
        "feishu.agent.app_id", agent_issues
    )
    agent_app_secret_configured = role_value_configured(
        "feishu.agent.app_secret", agent_issues
    )
    listener_ready = bool(
        listener_app_id_configured and listener_app_secret_configured
    )
    agent_ready = bool(agent_app_id_configured and agent_app_secret_configured)
    registry_valid = registry_error is None
    result = {
        "success": bool(
            registry_valid
            and not credential_issues
            and sdk_available
            and listener_ready
            and agent_ready
        ),
        "read_only": True,
        "target_registry": {
            "valid": registry_valid,
            "error": registry_error,
            "targets": [target.as_dict() for target in targets],
        },
        "credentials": {
            "listener_ingress": {
                "role": "listener",
                "ready": listener_ready,
                "app_id_configured": listener_app_id_configured,
                "app_secret_configured": listener_app_secret_configured,
                "issues": listener_issues,
            },
            "agent_worker": {
                "role": "agent",
                "ready": agent_ready,
                "app_id_configured": agent_app_id_configured,
                "app_secret_configured": agent_app_secret_configured,
                "issues": agent_issues,
            },
            "issues": credential_issues,
        },
        "sdk_available": sdk_available,
        "local_inboxes": {
            "holdings": OperationStateStore.inspect_holding_event_status(),
            "cash_flow": OperationStateStore.inspect_cash_flow_event_status(),
        },
        "remote_subscription_verified": False,
        "listener_connection_verified": False,
        "note": "local/config status only; no Feishu request was made",
    }
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_events_subscribe(args):
    from src.storage import require_feishu_backend

    require_feishu_backend("feishu bitable event listener")
    if not bool(args.confirm):
        raise SystemExit("events subscribe requires --confirm")
    from src.feishu.bitable_event_adapter import FeishuBitableEventAdapter

    targets = _combined_event_targets()
    result = FeishuBitableEventAdapter(targets=targets).subscribe()
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_events_listen(args):
    from src.storage import require_feishu_backend

    require_feishu_backend("feishu bitable event listener")
    if not bool(args.confirm):
        raise SystemExit("events listen requires --confirm")

    targets = _combined_event_targets()

    from src.app.cash_flow_event_completion_service import (
        CashFlowEventCompletionService,
    )
    from src.app.cash_flow_event_inbox_service import CashFlowEventInboxService
    from src.app.holding_event_inbox_service import HoldingEventInboxService
    from src.app.operation_state_store import OperationStateStore
    from src.feishu.bitable_event_adapter import FeishuBitableEventAdapter
    from src.service.application import PortfolioService

    holdings_target, cash_flow_target = targets
    storage = PortfolioService().storage
    store = OperationStateStore()
    holdings_inbox = HoldingEventInboxService(
        storage=storage,
        store=store,
        target=holdings_target,
    )
    completion = CashFlowEventCompletionService(
        storage=storage,
        operation_store=store,
    )
    cash_flow_inbox = CashFlowEventInboxService(
        store=store,
        record_handler=completion,
        terminal_failure_receipt_factory=completion.terminal_failure_receipts,
        target=cash_flow_target,
    )
    adapter = FeishuBitableEventAdapter(targets=targets)

    def accept(payload):
        outcomes = {
            "holdings": holdings_inbox.accept(payload),
            "cash_flow": cash_flow_inbox.accept(payload),
        }
        accepted_by = [
            name
            for name, outcome in outcomes.items()
            if bool(outcome.get("accepted"))
        ]
        if len(accepted_by) > 1:
            raise RuntimeError(
                "bitable event was accepted by multiple table handlers"
            )
        return {
            "success": all(outcome.get("success") for outcome in outcomes.values()),
            "accepted_by": accepted_by,
            "outcomes": outcomes,
        }

    stop_event = threading.Event()
    workers = [
        threading.Thread(
            target=holdings_inbox.run_worker_loop,
            kwargs={
                "stop_event": stop_event,
                "poll_seconds": float(args.poll_seconds),
                "limit": int(args.limit),
            },
            name="holdings-event-worker",
            daemon=True,
        ),
        threading.Thread(
            target=cash_flow_inbox.run_worker_loop,
            kwargs={
                "stop_event": stop_event,
                "poll_seconds": float(args.poll_seconds),
                "limit": int(args.limit),
            },
            name="cash-flow-event-worker",
            daemon=True,
        ),
    ]
    started_workers = []
    monitor_worker = None
    try:
        for worker in workers:
            worker.start()
            started_workers.append(worker)
        monitor_worker = _holding_monitor_worker(
            storage, store, stop_event, target=(holdings_target.file_token, holdings_target.table_id),
        )
        adapter.start(accept)
    finally:
        stop_event.set()
        for worker in started_workers:
            worker.join(timeout=10)
        if monitor_worker is not None:
            monitor_worker.join()
    result = {"success": True, "status": "stopped"}
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_cash(args):
    def via_service(client):
        return client.get_cash(account=_default_account(args.account))

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().get_cash(account=args.account)

    res = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    _dump(res, args.json)
    return res


def cmd_futu_sync(args):
    if not bool(args.dry_run) and not bool(args.confirm):
        raise SystemExit("Futu holdings write requires --confirm. Re-run without --write for dry-run.")
    if bool(args.allow_empty_stock_snapshot) and not bool(args.confirm):
        raise SystemExit("--allow-empty-stock-snapshot requires --confirm.")

    kwargs = {
        "account": _default_account(getattr(args, "account", None)),
        "dry_run": bool(args.dry_run),
        "confirm": bool(args.confirm),
        "allow_empty_stock_snapshot": bool(args.allow_empty_stock_snapshot),
    }

    def via_service(client):
        return client.sync_futu_holdings(**kwargs)

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().sync_futu_holdings(**kwargs)

    result = _service_or_fallback(args, via_service, direct, allow_fallback=False)
    _dump(result, args.json)
    return result


def cmd_futu_mmf_receipt(args):
    from src.app.mmf_transit_service import reconcile_app_receipt, record_app_receipt

    account = _default_account(args.account)
    shared = {
        "snapshot_id": args.snapshot_id,
        "receipt_id": args.receipt_id,
        "confirm": args.confirm,
    }
    if args.futu_cmd == "mmf-record":
        result = record_app_receipt(
            account, **shared, direction=args.direction, currency=args.currency,
            amount=args.amount, source_debit=args.source_debit, target_credit=args.target_credit,
            request_date=args.request_date, cancelled=args.cancelled,
        )
    else:
        result = reconcile_app_receipt(
            account, **shared, clearing_date=args.clearing_date, flow_ids=args.flow_id,
        )
    _dump(result, args.json)
    return result


def cmd_futu_mmf_publish(args):
    from src.app.mmf_transit_service import publish_mmf_funding

    result = publish_mmf_funding(args.account, confirm=args.confirm)
    _dump(result, args.json)
    return result


def cmd_futu_accounts(args):
    from src.app import FutuOpenApiBalanceProvider

    try:
        result = _call_backend(
            args,
            lambda: FutuOpenApiBalanceProvider(
                trd_market=str(args.market).upper(),
                verify_account=False,
            ).discover_accounts(),
        )
    except Exception:
        result = {
            "success": False,
            "read_only": True,
            "reason_code": "FUTU_ACCOUNT_DISCOVERY_FAILED",
            "error": "Futu account discovery failed",
        }
    _dump(result, args.json)
    return result


def cmd_cash_flow_reconcile(args):
    if bool(args.apply) and not bool(args.confirm):
        raise SystemExit("cash-flow reconcile --apply requires --confirm. Re-run without --apply for dry-run.")
    manual_values = (
        getattr(args, "exchange_rate", None),
        getattr(args, "rate_date", None),
        getattr(args, "rate_source", None),
    )
    manual_evidence = any(value not in (None, "") for value in manual_values)
    if manual_evidence:
        from src.domain.cash_flow_contracts import normalize_cash_flow_rate_source

        if not getattr(args, "record_id", None):
            raise SystemExit("manual FX evidence requires --record-id")
        if any(value in (None, "") for value in manual_values):
            raise SystemExit(
                "manual FX evidence requires --exchange-rate, --rate-date, and --rate-source"
            )
        try:
            rate_date = date.fromisoformat(str(args.rate_date))
        except ValueError as exc:
            raise SystemExit("--rate-date must be YYYY-MM-DD") from exc
        try:
            normalize_cash_flow_rate_source(str(args.rate_source))
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    else:
        rate_date = None

    def direct():
        from contextlib import ExitStack
        from src.app.cash_flow_effect_service import CashFlowEffectService
        from src.app.operation_state_store import OperationStateStore
        from src.process_lock import cash_flow_record_lock_key, host_quiesce_shared, process_lock
        from src.storage import create_storage

        operation_store = None
        storage = create_storage()
        with ExitStack() as lock_stack:
            if manual_evidence and bool(args.apply) and getattr(args, "record_id", None):
                cleaned_rid = str(args.record_id).strip()
                lock_stack.enter_context(host_quiesce_shared())
                lock_stack.enter_context(
                    process_lock(cash_flow_record_lock_key(cleaned_rid))
                )
                # Preflight existing FX confirmation under the record lock BEFORE mutating primary storage
                # so a conflicting manual correction fails closed without altering primary DB amounts.
                preflight_store = None
                resolve_ro = getattr(OperationStateStore, "resolve_db_path_read_only", None)
                if callable(resolve_ro):
                    ro_path = resolve_ro()
                    if ro_path.exists():
                        preflight_store = OperationStateStore(db_path=ro_path, read_only=True)
                elif callable(getattr(OperationStateStore, "latest_fx_confirmation", None)):
                    operation_store = OperationStateStore()
                    preflight_store = operation_store
                if (
                    preflight_store is not None
                    and callable(getattr(preflight_store, "latest_fx_confirmation", None))
                    and callable(getattr(preflight_store, "check_fx_confirmation_compatible", None))
                ):
                    existing_fx = preflight_store.latest_fx_confirmation(cleaned_rid)
                    if existing_fx is not None:
                        preview = storage.reconcile_cash_flows(
                            account=getattr(args, "account", None),
                            dry_run=True,
                            record_id=cleaned_rid,
                            manual_exchange_rate=getattr(args, "exchange_rate", None),
                            rate_date=rate_date,
                            rate_source=getattr(args, "rate_source", None),
                        )
                        if preview.get("success") is False:
                            return preview
                        preview_rows = [
                            row
                            for row in preview.get("rows") or []
                            if row.get("record_id") == cleaned_rid
                            and row.get("status") != "error"
                        ]
                        if len(preview_rows) != 1:
                            raise RuntimeError(
                                "manual FX confirmation requires exactly one valid cash_flow row"
                            )
                        prow = preview_rows[0]
                        pevid = dict(prow.get("fx_evidence") or {})
                        pfp = str(
                            prow.get("generated_fingerprint")
                            or prow.get("expected_generated_fingerprint")
                            or ""
                        ).strip()
                        if (
                            pevid.get("exchange_rate_evidence_type") != "manual_supplement"
                            or not pfp
                        ):
                            raise RuntimeError("manual FX confirmation lacks local evidence payload")
                        preflight_row_dict = {
                            "record_id": str(prow["record_id"]),
                            "flow_date": str(prow.get("flow_date") or pevid["exchange_rate_date"]),
                            "exchange_rate": str(prow["exchange_rate"]),
                            "cny_amount": str(prow["cny_amount"]),
                            "generated_fingerprint": pfp,
                        }
                        preflight_store.check_fx_confirmation_compatible(
                            record_id=str(prow["record_id"]),
                            row=preflight_row_dict,
                            source_hash=pfp,
                            exchange_rate=str(prow["exchange_rate"]),
                            exchange_rate_date=str(pevid["exchange_rate_date"]),
                            exchange_rate_source=str(pevid["exchange_rate_source"]),
                            exchange_rate_evidence_type=str(pevid["exchange_rate_evidence_type"]),
                            cny_amount=str(prow["cny_amount"]),
                        )
            result = storage.reconcile_cash_flows(
                account=getattr(args, "account", None),
                dry_run=not bool(args.apply),
                record_id=getattr(args, "record_id", None),
                manual_exchange_rate=getattr(args, "exchange_rate", None),
                rate_date=rate_date,
                rate_source=getattr(args, "rate_source", None),
            )
            if manual_evidence and bool(args.apply):
                if result.get("success") is False:
                    return result
                rows = [
                    row
                    for row in result.get("rows") or []
                    if row.get("record_id") == args.record_id
                    and row.get("status") != "error"
                ]
                if len(rows) != 1:
                    raise RuntimeError(
                        "manual FX confirmation requires exactly one valid cash_flow row"
                    )
                row = rows[0]
                evidence = dict(row.get("fx_evidence") or {})
                if evidence.get("exchange_rate_evidence_type") != "manual_supplement":
                    raise RuntimeError("manual FX confirmation lacks local evidence payload")
                generated_fingerprint = str(
                    row.get("generated_fingerprint") or ""
                ).strip()
                if (
                    row.get("completion_state") != "completed"
                    or not bool(row.get("readback_verified"))
                    or not generated_fingerprint
                ):
                    raise RuntimeError(
                        "manual FX confirmation refused: Feishu readback does not "
                        "match the applied reconciliation"
                    )
                fx_row_dict = {
                    "record_id": str(row["record_id"]),
                    "flow_date": str(row.get("flow_date") or evidence["exchange_rate_date"]),
                    "exchange_rate": str(row["exchange_rate"]),
                    "cny_amount": str(row["cny_amount"]),
                    "generated_fingerprint": generated_fingerprint,
                }
                if operation_store is None:
                    operation_store = OperationStateStore()
                atomic_record = getattr(
                    operation_store,
                    "record_fx_confirmation_if_absent_or_matching",
                    None,
                )
                if callable(atomic_record):
                    fx_res = atomic_record(
                        confirmation_id=uuid4().hex,
                        record_id=str(row["record_id"]),
                        row=fx_row_dict,
                        source_hash=generated_fingerprint,
                        exchange_rate=str(row["exchange_rate"]),
                        exchange_rate_date=str(evidence["exchange_rate_date"]),
                        exchange_rate_source=str(evidence["exchange_rate_source"]),
                        exchange_rate_evidence_type=str(evidence["exchange_rate_evidence_type"]),
                        cny_amount=str(row["cny_amount"]),
                        confirmation=CashFlowEffectService._operator_context(),
                    )
                    confirmation_id = fx_res["confirmation_id"]
                else:
                    confirmation_id = operation_store.record_fx_confirmation(
                        confirmation_id=uuid4().hex,
                        record_id=str(row["record_id"]),
                        source_hash=generated_fingerprint,
                        exchange_rate=str(row["exchange_rate"]),
                        exchange_rate_date=str(evidence["exchange_rate_date"]),
                        exchange_rate_source=str(evidence["exchange_rate_source"]),
                        exchange_rate_evidence_type=str(evidence["exchange_rate_evidence_type"]),
                        cny_amount=str(row["cny_amount"]),
                        confirmation=CashFlowEffectService._operator_context(),
                    )
                result = dict(result)
                result["fx_confirmation_id"] = confirmation_id
        return result

    res = _call_backend(args, direct)
    _emit_cash_flow_reconcile(res, args.json)
    return res


def cmd_cash_flow_duplicates(args):
    """Fresh read-only expected-key duplicate audit."""

    def direct():
        from src.storage import create_storage

        return create_storage().audit_cash_flow_duplicates(
            account=getattr(args, "account", None),
        )

    result = _call_backend(args, direct)
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_cash_flow_fx_import_legacy(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow fx-evidence import-legacy requires --confirm")
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    from src.app.operation_state_store import OperationStateStore

    legacy_path = args.legacy_db or CashFlowEffectStore.resolve_db_path()
    result = {
        "success": True,
        "legacy_db": str(legacy_path),
        **OperationStateStore().import_legacy_fx_confirmations(legacy_path),
    }
    _dump(result, bool(args.json))
    return result


def _cash_flow_effect_components():
    from src import config
    from src.app.cash_flow_effect_service import CashFlowEffectService
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    from src.storage import create_storage

    store = CashFlowEffectStore()
    store.assert_cutover(config.get("cash_flow.effects.cutover_date"))
    storage = create_storage()
    return storage, store, CashFlowEffectService(storage=storage, store=store)


def cmd_cash_flow_effects_init(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects init requires --confirm")

    def direct():
        from src import config
        from src.app.cash_flow_effect_service import CashFlowEffectService
        from src.app.cash_flow_effect_store import CashFlowEffectStore, parse_strict_iso_date
        from src.storage import create_storage

        path = CashFlowEffectStore.resolve_db_path()
        if path.exists():
            raise RuntimeError(
                f"cash-flow effect database already exists; init cannot rebaseline: {path}"
            )
        configured = config.get("cash_flow.effects.cutover_date")
        if not configured:
            raise RuntimeError(
                "set cash_flow.effects.cutover_date in the unified config "
                "before initialization"
            )
        if parse_strict_iso_date(
            configured,
            label="configured cash_flow.effects.cutover_date",
        ) != parse_strict_iso_date(args.cutover_date, label="cutover_date"):
            raise RuntimeError(
                "configured cash_flow.effects.cutover_date differs from init argument"
            )
        storage = create_storage()
        flows = CashFlowEffectService.load_authoritative_cash_flows(storage)
        holdings = storage.get_cash_holdings_fresh()
        store = CashFlowEffectStore.initialize(
            cutover_date=args.cutover_date,
            db_path=path,
        )
        service = CashFlowEffectService(storage=storage, store=store)
        initialized = service.initialize_from_snapshot(
            flows=flows,
            holdings=holdings,
        )
        return {
            "success": True,
            "integrity": store.integrity_check(),
            **initialized,
        }

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_review(args):
    def direct():
        _, _, service = _cash_flow_effect_components()
        return service.review(account=getattr(args, "account", None))

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_scan(args):
    def direct():
        _, store, service = _cash_flow_effect_components()
        try:
            result = service.scan(
                account=getattr(args, "account", None),
                enqueue_receipts=True,
            )
        except Exception:
            try:
                _dispatch_effect_receipts(store)
            except Exception:
                logging.getLogger(__name__).exception("Cash Flow error receipt dispatch failed")
            raise
        result = dict(result)
        result["receipts"] = _dispatch_effect_receipts(store)
        return result

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_list(args):
    def direct():
        _, _, service = _cash_flow_effect_components()
        return {
            "success": True,
            "effects": service.list_effects(
                account=getattr(args, "account", None),
                latest_only=not bool(args.all_versions),
            ),
        }

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_show(args):
    def direct():
        _, store, _ = _cash_flow_effect_components()
        effect = store.get_effect(args.effect_id)
        if not effect:
            raise KeyError(f"cash-flow effect not found: {args.effect_id}")
        return {
            "success": True,
            "effect": effect,
            "events": store.list_events(args.effect_id),
        }

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_preview(args):
    def direct():
        _, _, service = _cash_flow_effect_components()
        return service.preview(
            args.effect_id,
            external_action=getattr(args, "external_action", None),
            historical_apply=bool(args.historical_apply),
            **({"futu_posting": {"reference": args.futu_entry_ref, "posted_at": args.futu_posted_at}}
               if getattr(args, "futu_entry_ref", None) or getattr(args, "futu_posted_at", None) else {}),
        )

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def _dispatch_effect_receipts(store):
    from src.app.cash_flow_effect_receipt_service import (
        CashFlowEffectReceiptService,
    )

    return CashFlowEffectReceiptService(store=store).dispatch_pending()


def cmd_cash_flow_effects_confirm(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects confirm requires --confirm")

    def direct():
        _, store, service = _cash_flow_effect_components()
        result = service.confirm(
            args.effect_id,
            preview_hash=args.preview_hash,
            confirm=True,
            external_action=getattr(args, "external_action", None),
            historical_apply=bool(args.historical_apply),
            **({"futu_posting": {"reference": args.futu_entry_ref, "posted_at": args.futu_posted_at}}
               if getattr(args, "futu_entry_ref", None) or getattr(args, "futu_posted_at", None) else {}),
        )
        result = dict(result)
        result["receipts"] = _dispatch_effect_receipts(store)
        return result

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_record_only(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects record-only requires --confirm")

    def direct():
        _, store, service = _cash_flow_effect_components()
        result = service.record_only(args.effect_id, confirm=True)
        result = dict(result)
        result["receipts"] = _dispatch_effect_receipts(store)
        return result

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_retry(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects retry requires --confirm")

    def direct():
        _, store, service = _cash_flow_effect_components()
        result = service.retry(args.effect_id, confirm=True)
        result = dict(result)
        result["receipts"] = _dispatch_effect_receipts(store)
        return result

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_audit(args):
    def direct():
        _, _, service = _cash_flow_effect_components()
        return service.audit(account=args.account)

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_recover(args):
    is_apply = bool(getattr(args, "apply", False))
    is_confirm = bool(getattr(args, "confirm", False))
    if is_apply and not is_confirm:
        raise SystemExit("cash-flow effects recover --apply requires --confirm")

    def direct():
        _, _, service = _cash_flow_effect_components()
        return service.recover(
            args.effect_id,
            dry_run=not is_apply,
            confirm=is_confirm,
        )

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_resolve_legacy_applying(args):
    is_confirm = bool(getattr(args, "confirm", False))
    is_dry_run = bool(getattr(args, "dry_run", False)) or not is_confirm

    def direct():
        _, _, service = _cash_flow_effect_components()
        return service.resolve_legacy_applying(
            args.effect_id,
            decision=args.decision,
            reason=args.reason,
            observed_snapshot_digest=getattr(args, "observed_snapshot_digest", None),
            observed_balance=getattr(args, "observed_balance", None),
            dry_run=is_dry_run,
            confirm=is_confirm and not bool(getattr(args, "dry_run", False)),
        )

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_backup(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects backup requires --confirm")

    def direct():
        _, store, _ = _cash_flow_effect_components()
        return store.backup(args.output)

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_audit_timestamp(args):
    """Explicit local maintenance; never use service fallback or a scan."""
    if not bool(getattr(args, "no_service", False)):
        raise SystemExit("audit-timestamp requires explicit --no-service on the deployment host")
    if args.apply and (not args.confirm or not args.backup):
        raise SystemExit("audit-timestamp --apply requires --confirm and --backup")
    if not args.apply and (args.confirm or args.backup):
        raise SystemExit("--confirm/--backup are only valid with --apply")

    def direct():
        from src.maintenance.cash_flow_audit_timestamp import CashFlowAuditTimestampRecovery
        from src.storage import create_storage

        recovery = CashFlowAuditTimestampRecovery(storage=create_storage())
        if args.apply:
            return recovery.apply(
                account=args.account, plan=json.loads(Path(args.plan_file).read_text()),
                confirm=True, backup=args.backup,
            )
        plan = recovery.plan(account=args.account)
        # Plans contain private record identities. Never overwrite an approved
        # plan, and do not expose it through ordinary CLI stdout.
        descriptor = os.open(args.plan_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(plan, stream, ensure_ascii=False, indent=2)
            stream.write(chr(10))
        return {"success": True, "plan_file": args.plan_file,
                "plan_digest": plan["plan_digest"],
                "eligible": len(plan["candidates"]), "skipped": len(plan["skipped"]),
                "workflow_writes": 0}

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_compensation_list(args):
    from src.app.compensation_service import CompensationService

    tasks = CompensationService().list_tasks(include_resolved=bool(args.include_resolved))
    result = {"success": True, "count": len(tasks), "tasks": tasks}
    _dump(result, args.json)
    return result


def cmd_compensation_retry(args):
    if not bool(args.confirm):
        raise SystemExit("compensation retry requires --confirm")
    from src.service.application import PortfolioService

    result = _call_backend(
        args,
        lambda: PortfolioService().portfolio.compensation.retry(args.task_id, confirm=True),
    )
    _dump(result, args.json)
    return result


def cmd_accounts(args):
    def via_service(client):
        return client.list_accounts(include_default=not bool(args.exclude_default))

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().list_accounts(include_default=not bool(args.exclude_default))

    res = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    _dump(res, args.json)
    return res


def cmd_overview(args):
    def via_service(client):
        return client.multi_account_overview(
            accounts=args.accounts,
            price_timeout=args.timeout,
            include_details=bool(args.details),
        )

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().multi_account_overview(
            accounts=args.accounts,
            price_timeout=args.timeout,
            include_details=bool(args.details),
        )

    res = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    _dump(res, args.json)
    return res


def cmd_nav(args):
    def via_service(client):
        return client.get_nav(account=_default_account(args.account), days=int(getattr(args, "days", 30)))

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().get_nav(account=args.account, days=int(getattr(args, "days", 30)))

    res = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    _dump(res, args.json)
    return res


def cmd_nav_record(args):
    if not bool(args.dry_run) and not bool(args.confirm):
        raise SystemExit("nav record write requires --confirm. Re-run without --write for dry-run.")

    def via_service(client):
        kwargs = {
            "account": _default_account(args.account),
            "price_timeout": args.timeout,
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
            "overwrite_existing": bool(args.overwrite),
            "use_bulk_persist": bool(args.use_bulk_persist),
        }
        if getattr(args, "nav_date", None):
            kwargs["nav_date"] = args.nav_date
        if getattr(args, "run_id", None):
            kwargs["run_id"] = args.run_id
        return client.record_nav(**kwargs)

    def direct():
        from src.service.application import PortfolioService

        kwargs = {
            "account": args.account,
            "price_timeout": args.timeout,
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
            "overwrite_existing": bool(args.overwrite),
            "use_bulk_persist": bool(args.use_bulk_persist),
        }
        if getattr(args, "nav_date", None):
            kwargs["nav_date"] = args.nav_date
        if getattr(args, "run_id", None):
            kwargs["run_id"] = args.run_id
        return PortfolioService().record_nav(**kwargs)

    res = _service_or_fallback(args, via_service, direct, allow_fallback=False)
    _dump(res, args.json)
    return res


def cmd_positions_distribution(args):
    accounts = getattr(args, "accounts", None)
    group_cash = bool(getattr(args, "group_cash", False))
    by_asset = bool(getattr(args, "by_asset", False) or group_cash)
    include_value = not bool(getattr(args, "no_value", False))

    def via_service(client):
        kwargs = {
            "by_asset": by_asset,
            "include_value": include_value,
        }
        if group_cash:
            kwargs["group_cash"] = True
        if accounts is not None:
            kwargs["accounts"] = accounts
        else:
            kwargs["account"] = _default_account(args.account)
        return client.get_distribution(**kwargs)

    def direct():
        from src.service.application import PortfolioService

        kwargs = {
            "by_asset": by_asset,
            "include_value": include_value,
        }
        if group_cash:
            kwargs["group_cash"] = True
        if accounts is not None:
            kwargs["accounts"] = accounts
        else:
            kwargs["account"] = args.account
        return PortfolioService().get_distribution(**kwargs)

    res = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    _emit_distribution(res, args.json)
    return res


def cmd_daily(args):
    if not bool(args.dry_run) and not bool(args.confirm):
        raise SystemExit("daily write requires --confirm. Re-run without --write for dry-run.")

    from src import config

    account = args.account or config.get_account()

    def via_service(client):
        bundle_kwargs = {
            "account": account,
            "price_timeout": args.timeout,
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
            "overwrite_existing": bool(args.overwrite),
            "use_bulk_persist": bool(args.use_bulk_persist),
        }
        if getattr(args, "nav_date", None):
            bundle_kwargs["nav_date"] = args.nav_date
        if getattr(args, "run_id", None):
            bundle_kwargs["run_id"] = args.run_id
        return _daily_parts_from_bundle(client.daily_report_bundle(**bundle_kwargs))

    def direct():
        from src.service.application import PortfolioService

        bundle_kwargs = {
            "account": account,
            "price_timeout": args.timeout,
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
            "overwrite_existing": bool(args.overwrite),
            "use_bulk_persist": bool(args.use_bulk_persist),
        }
        if getattr(args, "nav_date", None):
            bundle_kwargs["nav_date"] = args.nav_date
        if getattr(args, "run_id", None):
            bundle_kwargs["run_id"] = args.run_id
        return _daily_parts_from_bundle(PortfolioService().daily_report_bundle(**bundle_kwargs))

    nav_result, distribution_result = _service_or_fallback(
        args, via_service, direct, allow_fallback=False
    )
    success = bool(nav_result.get("success")) and bool(distribution_result.get("success"))
    payload = {
        "success": success,
        "command": "daily",
        "account": account,
        "dry_run": bool(args.dry_run),
        "nav": nav_result,
        "distribution": distribution_result,
    }
    payload_run_id = nav_result.get("run_id") or getattr(args, "run_id", None)
    if payload_run_id:
        payload["run_id"] = payload_run_id
    if not success:
        payload["status"] = "failed"
    _emit_daily(payload, args.json)
    return payload


def cmd_daily_job(args):
    from src.app.nav_account_scope import resolve_nav_accounts

    try:
        resolve_nav_accounts(getattr(args, "accounts", None), account=getattr(args, "account", None))
    except ValueError as exc:
        result = {"success": False, "status": "invalid_account_scope",
                  "error_code": "NAV_ACCOUNT_SCOPE_REJECTED", "error": str(exc), "items": []}
        _dump(result, bool(args.json))
        return result
    if not bool(args.dry_run) and not bool(args.confirm):
        raise SystemExit("daily-job write requires --confirm. Re-run without --write for dry-run.")

    def job_kwargs():
        kwargs = {
            "account": getattr(args, "account", None),
            "accounts": getattr(args, "accounts", None),
            "nav_date": getattr(args, "nav_date", None),
            "run_date": getattr(args, "run_date", None),
            "price_timeout": args.timeout,
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
            "overwrite_existing": bool(args.overwrite),
            "use_bulk_persist": bool(args.use_bulk_persist),
            "sync_futu_cash_mmf": bool(args.sync_futu_cash_mmf),
            "force_non_business_day": bool(args.force_non_business_day),
            "run_id": getattr(args, "run_id", None),
            "valuation_ref": getattr(args, "valuation_ref", None),
        }
        if bool(getattr(args, "include_disabled_accounts", False)):
            kwargs["include_disabled_accounts"] = True
        if getattr(args, "sync_futu_dry_run", None) is not None:
            kwargs["sync_futu_dry_run"] = bool(args.sync_futu_dry_run)
        return {key: value for key, value in kwargs.items() if value is not None}

    def via_service(client):
        return client.daily_nav_job(**job_kwargs())

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().daily_nav_job(**job_kwargs())

    res = _service_or_fallback(args, via_service, direct, allow_fallback=False)
    if args.json:
        _dump(res, True)
    else:
        _print_daily_job(res)
    return res


def cmd_nav_duplicates(args):
    def via_service(client):
        return client.audit_nav_history_duplicates(account=getattr(args, "account", None))

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().audit_nav_history_duplicates(account=getattr(args, "account", None))

    res = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    _dump(res, args.json)
    return res


def cmd_nav_evidence_prepare_historical(args):
    if bool(args.write) and (
        not bool(args.confirm) or not str(args.expected_digest or "").strip()
    ):
        raise SystemExit(
            "historical evidence write requires --confirm and --expected-digest"
        )

    from src.service.application import PortfolioService

    result = _call_backend(
        args,
        lambda: PortfolioService().prepare_historical_nav_valuation_evidence(
            account=args.account,
            nav_date=args.nav_date,
            source_run_id=args.source_run_id,
            expected_holdings_digest=args.expected_holdings_digest,
            expected_cash_flow_fingerprint=(
                args.expected_cash_flow_fingerprint
            ),
            source_effect_store_revision=args.source_effect_store_revision,
            valuation_as_of=args.valuation_as_of,
            usdcny=args.usdcny,
            hkdcny=args.hkdcny,
            write=bool(args.write),
            confirm=bool(args.confirm),
            expected_digest=args.expected_digest,
        ),
    )
    _dump(result, bool(args.json))
    return result


def cmd_config_inspect(args):
    from src import config

    keys = None
    if getattr(args, "keys", None):
        keys = [item.strip() for item in args.keys.split(",") if item.strip()]
    res = config.inspect_config(keys=keys, redact=not bool(args.show_secrets))
    _dump(res, args.json)
    return res


def _futu_sdk():
    for module in ("futu", "moomoo"):
        try:
            return __import__(module)
        except Exception:
            pass
    return None


def cmd_ls(args):
    from src import config
    import yaml

    config_file = config.get_config_file()
    if config_file.exists():
        try:
            config._load_structured_config(config_file)
        except (OSError, ValueError, json.JSONDecodeError, yaml.YAMLError):
            result = {
                "success": False,
                "config_file": str(config_file),
                "error": "config file is unreadable or invalid",
            }
            _dump(result, args.json)
            return result
    account, account_source = config.get_with_source("account", "default")
    quality_accounts, quality_source = config.get_with_source("quality.accounts", [])
    profiles, profiles_source = config.get_with_source("futu.profiles", {})
    if isinstance(quality_accounts, str):
        quality_accounts = quality_accounts.split(",")
    if not isinstance(quality_accounts, (list, tuple)):
        quality_accounts = []
    quality_names = [str(item).strip() for item in quality_accounts if str(item).strip()]
    futu_names = sorted(str(item) for item in profiles) if isinstance(profiles, dict) else []
    sdk = _call_backend(args, _futu_sdk) if futu_names else None
    next_steps = ["pm config doctor"]
    if not config_file.exists():
        next_steps.insert(0, "pm config init")
    if quality_names:
        next_steps.append("pm config quality-preflight")
    if futu_names:
        next_steps.append("pm config futu-preflight")
    result = {
        "success": True,
        "config_file": str(config_file),
        "config_file_exists": config_file.exists(),
        "account": {"value": account, "source": account_source},
        "quality_accounts": {"values": quality_names, "source": quality_source},
        "futu_accounts": {"values": futu_names, "source": profiles_source},
        "futu_sdk": {
            "importable": sdk is not None if futu_names else None,
            "module": sdk.__name__ if sdk else None,
            "version": str(getattr(sdk, "__version__", "unknown")) if sdk else None,
        },
        "next_steps": next_steps,
    }
    if args.json:
        _dump(result, True)
    else:
        print(f"Config: {config_file} ({'present' if config_file.exists() else 'missing'})")
        print(f"Account: {account} ({account_source})")
        print(f"Quality accounts: {', '.join(quality_names) or 'none'} ({quality_source})")
        print(f"Futu accounts: {', '.join(futu_names) or 'none'} ({profiles_source})")
        if futu_names:
            print(f"Futu SDK: {sdk.__name__} {getattr(sdk, '__version__', 'unknown')}" if sdk else "Futu SDK: unavailable in this Python")
        print("Next: " + " → ".join(next_steps))
    return result


def cmd_config_init(args):
    from src import config

    target = config.get_config_file()
    template = REPO_ROOT / "config.example.yaml"
    if target.exists() or target.is_symlink():
        result = {"success": True, "status": "unchanged", "config_file": str(target)}
    elif not args.apply:
        result = {
            "success": True,
            "status": "preview",
            "config_file": str(target),
            "template": str(template),
            "next_step": "pm config init --apply --confirm",
        }
    elif not args.confirm:
        result = {"success": False, "status": "confirmation_required", "config_file": str(target)}
    else:
        temporary = None
        try:
            contents = template.read_bytes()
            descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
            with os.fdopen(descriptor, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, target)
            config.reload_config()
            result = {
                "success": target.read_bytes() == contents,
                "status": "created",
                "config_file": str(target),
                "next_step": "pm config doctor",
            }
        except FileExistsError:
            result = {"success": False, "status": "already_exists", "config_file": str(target)}
        except OSError as exc:
            result = {"success": False, "status": "write_failed", "config_file": str(target), "error": exc.strerror}
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
    _dump(result, args.json)
    return result


def cmd_config_doctor(args):
    from src import config

    res = config.validate_deploy_config(
        require_futu=bool(args.require_futu),
        require_quality=bool(args.require_quality),
        require_secure_feishu=bool(args.require_secure_feishu),
    )
    _dump(res, args.json)
    return res


def cmd_config_quality_preflight(args):
    from src import config

    issues = []
    try:
        token = config.get("quality.read_token")
    except config.FeishuCredentialConfigError as exc:
        issues.append(exc.as_issue())
        token = None
    if not token and not issues:
        issues.append({"key": "quality.read_token", "error": "missing quality read token"})
    if not config.get("quality.accounts"):
        issues.append({"key": "quality.accounts", "error": "at least one quality account is required"})
    result = {"success": not issues, "issues": issues}
    _dump(result, args.json)
    return result


def cmd_config_futu_preflight(args):
    """Read-only launchd-context gate for the two scheduled Futu accounts."""
    from src import config

    issues = []
    sdk = _futu_sdk()
    if sdk is None:
        issues.append({"key": "futu.sdk", "error": "SDK is not importable in this interpreter"})

    profiles = {}
    for account in ("lx", "sy"):
        try:
            profiles[account] = config.get_futu_account_settings(account)
        except (TypeError, ValueError):
            issues.append({"key": f"futu.profiles.{account}", "error": "invalid account mapping"})
    if len(profiles) == 2 and profiles["lx"]["acc_id"] == profiles["sy"]["acc_id"]:
        issues.append({"key": "futu.profiles", "error": "duplicate broker account"})

    opend = []
    if sdk is not None and not issues:
        for host, port in sorted({(item["host"], item["port"]) for item in profiles.values()}):
            context = None
            try:
                context = sdk.OpenQuoteContext(host=host, port=port)
                code, state = context.get_global_state()
                ready = (
                    code == sdk.RET_OK
                    and isinstance(state, dict)
                    and state.get("program_status_type") == "READY"
                    and state.get("qot_logined") in (True, 1, "1")
                    and state.get("trd_logined") in (True, 1, "1")
                )
            except Exception:
                ready = False
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        ready = False
            opend.append({"host": host, "port": port, "ready": ready})
            if not ready:
                issues.append({"key": "futu.opend", "error": "OpenD is not login-ready"})

    result = {
        "success": not issues,
        "read_only": True,
        "sdk_version": str(getattr(sdk, "__version__", "unknown")) if sdk else None,
        "accounts": sorted(profiles),
        "opend": opend,
        "issues": issues,
    }
    _dump(result, args.json)
    return result


def cmd_quality_status(args):
    def via_service(client):
        return client.quality_status()

    def direct():
        from src.service.application import PortfolioService

        payload = PortfolioService().quality_status()
        if payload is None:
            return {"success": False, "error": "quality status is unavailable"}
        return payload

    result = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    _dump(result, args.json)
    return result


def cmd_quality_refresh(args):
    from src import config
    from src.service.application import PortfolioService

    accounts = (
        [item.strip().lower() for item in args.accounts.split(",") if item.strip()]
        if args.accounts
        else config.get_quality_accounts()
    )
    result = _call_backend(
        args,
        lambda: PortfolioService().refresh_quality_status(accounts=accounts),
    )
    _dump(result, args.json)
    return result


def cmd_report(args):
    if not bool(args.preview):
        raise SystemExit(
            "pm report is preview-only. Re-run with --preview, or use "
            "scripts/publish_daily_report.py for the official daily report."
        )

    def via_service(client):
        return client.generate_report(
            account=_default_account(args.account),
            report_type=args.type,
            price_timeout=args.timeout,
        )

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().generate_report(
            account=args.account,
            report_type=args.type,
            price_timeout=args.timeout,
        )

    res = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    if isinstance(res, dict):
        res.setdefault("preview_only", True)
        res.setdefault("canonical_entrypoint", "scripts/publish_daily_report.py")
    _dump(res, args.json)
    return res


def cmd_init_nav(args):
    if not bool(args.confirm) and not bool(args.dry_run):
        raise SystemExit("init-nav write requires --confirm. Re-run with --dry-run or add --confirm.")

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().init_nav_history(
            date_str=args.date,
            price_timeout=args.timeout,
            dry_run=bool(args.dry_run),
            confirm=bool(args.confirm),
            use_bulk_persist=bool(args.use_bulk_persist),
            account=args.account,
        )

    res = _call_backend(args, direct)
    _dump(res, args.json)
    return res


def cmd_receipts_dispatch(args):
    if not bool(args.confirm):
        raise SystemExit("receipts dispatch requires --confirm")
    from src.app.nav_receipt_outbox_service import NavReceiptOutboxService
    from src.app.operation_receipt_outbox_service import OperationReceiptOutboxService
    from src.app.cash_flow_effect_receipt_service import CashFlowEffectReceiptService
    from src.app.cash_flow_effect_store import CashFlowEffectStore

    def dispatch_cash_effects():
        path = CashFlowEffectStore.resolve_db_path()
        if not path.exists():
            return {"success": True, "status": "not_activated", "attempted": 0}
        return CashFlowEffectReceiptService(store=CashFlowEffectStore(path)).dispatch_pending(
            limit=int(args.limit),
        )

    branches = {}
    for name, dispatch in (
        ("nav", lambda: NavReceiptOutboxService().dispatch_pending(limit=int(args.limit))),
        (
            "operations",
            lambda: OperationReceiptOutboxService().dispatch_pending(limit=int(args.limit)),
        ),
        ("cash_flow_effects", dispatch_cash_effects),
    ):
        try:
            branches[name] = dispatch()
        except Exception as exc:
            branches[name] = {
                "success": False,
                "error": str(exc) or exc.__class__.__name__,
            }
    result = {
        "success": all(bool(item.get("success")) for item in branches.values()),
        "branches": branches,
    }
    _dump(result, bool(args.json))
    return result


def cmd_receipts_resolve(args):
    if not bool(args.confirm):
        raise SystemExit("receipts resolve requires --confirm")
    from src.app.holdings_workflow_service import operator_context
    from src.app.operation_receipt_outbox_service import OperationReceiptOutboxService

    result = OperationReceiptOutboxService().resolve_unknown(
        receipt_key=args.receipt_key,
        decision=args.decision,
        operator_context=operator_context(command_mode="receipts_resolve"),
    )
    _dump(result, bool(args.json))
    return result


def cmd_storage_init(args):
    from src.storage.sqlite.backup import init_sqlite_storage

    backend = str(args.backend or "").strip().lower()
    if backend != "sqlite":
        res = {
            "success": False,
            "code": "UNSUPPORTED_STORAGE_BACKEND",
            "error": f"pm storage init only supports --backend sqlite, got {args.backend!r}",
        }
        _dump(res, bool(args.json))
        return res
    try:
        res = init_sqlite_storage(
            cutover_date=args.cutover_date,
            confirm=bool(args.confirm),
            require_configured_cutover=True,
        )
    except Exception as exc:
        res = {
            "success": False,
            "code": getattr(exc, "code", None) or type(exc).__name__,
            "error": str(exc),
        }
    _dump(res, bool(args.json))
    return res


def cmd_storage_export_readonly(args):
    from src.storage.sqlite.backup import export_readonly

    try:
        res = export_readonly(out_path=args.out)
    except Exception as exc:
        res = {
            "success": False,
            "code": getattr(exc, "code", None) or type(exc).__name__,
            "error": str(exc),
        }
    _dump(res, bool(args.json))
    return res


def _parse_finite_non_negative_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(
            f"timeout must be a finite non-negative number, got {raw!r}"
        )
    return value


def cmd_storage_backup(args):
    from src.storage.sqlite.backup import backup_consistent_recovery

    if args.mode != "consistent-recovery":
        res = {
            "success": False,
            "code": "UNSUPPORTED_BACKUP_MODE",
            "error": f"unsupported backup mode: {args.mode!r}",
        }
        _dump(res, bool(args.json))
        return res
    try:
        timeout = float(args.timeout)
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError(f"timeout must be a finite non-negative number, got {args.timeout!r}")
        res = backup_consistent_recovery(
            out_dir=args.out,
            quiesce_mode=args.quiesce_mode,
            timeout=timeout,
        )
    except Exception as exc:
        res = {
            "success": False,
            "code": getattr(exc, "code", None) or type(exc).__name__,
            "error": str(exc),
        }
    _dump(res, bool(args.json))
    return res


def cmd_storage_restore(args):
    from src.storage.sqlite.backup import restore_consistent_recovery

    verify_only = not bool(args.apply)
    try:
        res = restore_consistent_recovery(
            from_dir=args.from_dir,
            target_data_dir=args.target_data_dir,
            verify_only=verify_only,
            confirm=bool(args.confirm),
            expected_manifest_sha256=getattr(args, "expected_manifest_sha256", None),
        )
    except Exception as exc:
        res = {
            "success": False,
            "code": getattr(exc, "code", None) or type(exc).__name__,
            "error": str(exc),
        }
    _dump(res, bool(args.json))
    return res


def _storage_error_payload(exc: Exception) -> dict:
    payload = {
        "success": False,
        "code": getattr(exc, "code", None) or type(exc).__name__,
        "error": str(exc),
    }
    details = getattr(exc, "details", None)
    if isinstance(details, dict) and details:
        payload["details"] = details
    return payload


def cmd_storage_audit_feishu(args):
    from src.maintenance.sqlite_migration import audit_feishu_for_migration

    try:
        res = audit_feishu_for_migration(
            from_export_dir=getattr(args, "from_export_dir", None),
            export_dir=getattr(args, "export_dir", None),
            include_transactions=not bool(getattr(args, "no_transactions", False)),
            data_dir=getattr(args, "data_dir", None),
            effects_db_path=getattr(args, "effects_db", None),
            check_local_workflow=not bool(getattr(args, "skip_workflow_audit", False)),
        )
    except Exception as exc:
        res = _storage_error_payload(exc)
    _dump(res, bool(args.json))
    return res


def cmd_storage_import_feishu(args):
    from src.maintenance.sqlite_migration import import_feishu_to_sqlite

    dry_run = not bool(getattr(args, "apply", False))
    try:
        res = import_feishu_to_sqlite(
            target_path=args.target,
            from_export_dir=getattr(args, "from_export_dir", None),
            include_transactions=not bool(getattr(args, "no_transactions", False)),
            dry_run=dry_run,
            confirm=bool(getattr(args, "confirm", False)),
            data_dir=getattr(args, "data_dir", None),
            effects_db_path=getattr(args, "effects_db", None),
            check_local_workflow=not bool(getattr(args, "skip_workflow_audit", False)),
        )
    except Exception as exc:
        res = _storage_error_payload(exc)
    _dump(res, bool(args.json))
    return res


def cmd_storage_parity_check(args):
    from src.maintenance.sqlite_migration import run_parity_check

    raw_accounts = getattr(args, "accounts", None)
    parsed_accounts = (
        [item.strip().lower() for item in str(raw_accounts).split(",") if item.strip()]
        if raw_accounts is not None
        else None
    )
    try:
        res = run_parity_check(
            sqlite_path=args.sqlite,
            from_export_dir=getattr(args, "from_export_dir", None),
            accounts=parsed_accounts,
            as_of_month=getattr(args, "as_of_month", None),
            data_dir=getattr(args, "data_dir", None),
            effects_db_path=getattr(args, "effects_db", None),
            operation_db_path=getattr(args, "operation_db", None),
            existing_nav_date=getattr(args, "existing_nav_date", None),
            calculable_nav_date=getattr(args, "nav_date", None),
            include_l2=not bool(getattr(args, "skip_l2", False)),
            include_shadow=not bool(getattr(args, "skip_shadow", False)),
            out_sqlite_shadow_effects_path=getattr(args, "shadow_effects_out", None),
        )
    except Exception as exc:
        res = _storage_error_payload(exc)
    _dump(res, bool(args.json))
    return res


def cmd_storage_cutover_baseline(args):
    from src.maintenance.sqlite_migration import prepare_cutover_baseline

    raw_accounts = getattr(args, "rehearsal_accounts", None)
    parsed_accounts = (
        [item.strip().lower() for item in str(raw_accounts).split(",") if item.strip()]
        if raw_accounts
        else None
    )
    try:
        timeout = float(args.timeout)
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError(f"timeout must be a finite non-negative number, got {args.timeout!r}")
        res = prepare_cutover_baseline(
            recovery_dir=args.recovery_dir,
            baseline_out=args.out,
            data_dir=getattr(args, "data_dir", None),
            quiesce_mode=args.quiesce_mode,
            timeout=timeout,
            shadow_effects_db_path=getattr(args, "shadow_effects_db", None),
            rehearsal_accounts=parsed_accounts,
            rehearsal_nav_date=getattr(args, "rehearsal_nav_date", None),
        )
    except Exception as exc:
        res = _storage_error_payload(exc)
    _dump(res, bool(args.json))
    return res


def cmd_storage_verify_t0(args):
    from src.maintenance.sqlite_migration import verify_cutover_t0_baseline

    try:
        res = verify_cutover_t0_baseline(args.baseline)
    except Exception as exc:
        res = _storage_error_payload(exc)
    _dump(res, bool(args.json))
    return res


def cmd_storage_diff_baseline(args):
    from src.maintenance.sqlite_migration import diff_baseline

    try:
        timeout = float(getattr(args, "timeout", 30.0))
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError(f"timeout must be a finite non-negative number, got {args.timeout!r}")
        res = diff_baseline(
            baseline_path=args.baseline,
            data_dir=getattr(args, "data_dir", None),
            timeout=timeout,
        )
    except Exception as exc:
        res = _storage_error_payload(exc)
    _dump(res, bool(args.json))
    return res


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pm", description="portfolio-management CLI")
    p.set_defaults(func=cmd_ls)
    p.add_argument("--json", action="store_true", help="output JSON")
    p.add_argument("--account", default=None, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
    p.add_argument("--service-url", default=None, help="local service URL; defaults to config/PORTFOLIO_SERVICE_URL")
    p.add_argument("--service-timeout", type=float, default=0.5, help="local service timeout seconds before read fallback or write failure")
    p.add_argument("--no-service", action="store_true", help="bypass local service and call the direct local fallback")
    p.add_argument("--require-service", action="store_true", help="fail instead of falling back when local service is unavailable")
    p.add_argument("--debug-internal", action="store_true", help="Do not suppress internal stdout prints (debug only).")

    sp = p.add_subparsers(dest="cmd")

    # Allow putting global flags after the subcommand (e.g. `pm cash --json`).
    # argparse doesn't support this natively; we implement it by also adding --json
    # to each subparser.
    def add_service_args(subparser):
        subparser.add_argument("--service-url", default=argparse.SUPPRESS, help="local service URL")
        subparser.add_argument("--service-timeout", type=float, default=argparse.SUPPRESS, help="local service timeout seconds before read fallback or write failure")
        subparser.add_argument("--no-service", action="store_true", default=argparse.SUPPRESS, help="bypass local service and call the direct local fallback")
        subparser.add_argument("--require-service", action="store_true", default=argparse.SUPPRESS, help="fail instead of falling back when local service is unavailable")

    def add_nav_write_args(subparser):
        subparser.add_argument("--timeout", type=int, default=30, help="price timeout seconds (default 30)")
        subparser.add_argument("--nav-date", default=None, help="NAV date (YYYY-MM-DD); defaults to Beijing today")
        subparser.add_argument("--dry-run", action="store_true", default=True, help="preview only (default)")
        subparser.add_argument("--write", dest="dry_run", action="store_false", help="actually write nav_history")
        subparser.add_argument("--confirm", action="store_true", help="required with --write")
        overwrite_group = subparser.add_mutually_exclusive_group()
        overwrite_group.add_argument(
            "--overwrite",
            action="store_true",
            default=False,
            help="overwrite an existing NAV row for the same date",
        )
        overwrite_group.add_argument(
            "--no-overwrite",
            dest="overwrite",
            action="store_false",
            help=argparse.SUPPRESS,
        )
        subparser.add_argument("--use-bulk-persist", action="store_true", help="use nav_history bulk upsert path")
        subparser.add_argument("--run-id", default=None, help="operator-supplied run id for tracing")
        subparser.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
        subparser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")

    def add_daily_job_args(subparser):
        subparser.add_argument("--timeout", type=int, default=30, help="price timeout seconds (default 30)")
        subparser.add_argument("--nav-date", default=None, help="NAV date (YYYY-MM-DD), or auto for previous business day before run date")
        subparser.add_argument("--run-date", default=None, help="Job run date used when --nav-date is omitted/auto")
        subparser.add_argument("--accounts", default=None, help="comma-separated accounts; defaults to current non-zero holdings accounts")
        subparser.add_argument("--account", default=argparse.SUPPRESS, help="single account to operate on")
        subparser.add_argument("--dry-run", action="store_true", default=True, help="preview only (default)")
        subparser.add_argument("--write", dest="dry_run", action="store_false", help="actually write nav_history")
        subparser.add_argument("--confirm", action="store_true", help="required with --write")
        subparser.add_argument("--overwrite", action="store_true", help="overwrite an existing NAV row for the same date")
        subparser.add_argument("--use-bulk-persist", action="store_true", help="use nav_history bulk upsert path")
        subparser.add_argument("--sync-futu-cash-mmf", action="store_true", help="observe Futu per-currency CASH and sync MMF before each account snapshot")
        subparser.add_argument("--sync-futu-dry-run", dest="sync_futu_dry_run", action="store_true", default=None, help="preview Futu CASH observation/MMF sync without writes")
        subparser.add_argument("--sync-futu-write", dest="sync_futu_dry_run", action="store_false", help="persist MMF sync and CASH reconciliation observations when NAV is also writing")
        subparser.add_argument("--force-non-business-day", action="store_true", help="run even when calendar marks the NAV date non-business")
        subparser.add_argument("--include-disabled-accounts", action="store_true", help="include archived or nav_enabled=0 accounts in daily NAV job")
        subparser.add_argument("--run-id", default=None, help="operator-supplied run id for tracing")
        subparser.add_argument(
            "--valuation-ref",
            default=None,
            help="server-side immutable valuation reference for one-account replay",
        )
        subparser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")

    p_daily = sp.add_parser("daily", help="calculate daily NAV and position distribution; dry-run by default")
    add_nav_write_args(p_daily)
    add_service_args(p_daily)
    p_daily.set_defaults(func=cmd_daily)

    p_daily_job = sp.add_parser("daily-job", help="run the unified single/multi-account daily NAV job")
    add_daily_job_args(p_daily_job)
    add_service_args(p_daily_job)
    p_daily_job.set_defaults(func=cmd_daily_job)

    p_ls = sp.add_parser("ls", help="show local configuration and next checks")
    p_ls.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_ls.set_defaults(func=cmd_ls)

    p_config = sp.add_parser("config", help="initialize, inspect and validate deployment config")
    config_sub = p_config.add_subparsers(dest="config_cmd", required=True)
    p_config_init = config_sub.add_parser("init", help="preview or create config.yaml from the example without overwriting")
    p_config_init.add_argument("--apply", action="store_true", help="create the config file only if absent")
    p_config_init.add_argument("--confirm", action="store_true", help="required with --apply")
    p_config_init.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_config_init.set_defaults(func=cmd_config_init)
    p_config_inspect = config_sub.add_parser("inspect", help="show effective config values and sources")
    p_config_inspect.add_argument("--keys", default=None, help="comma-separated config keys to inspect")
    p_config_inspect.add_argument("--show-secrets", action="store_true", help="show unredacted secret values")
    p_config_inspect.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_config_inspect.set_defaults(func=cmd_config_inspect)
    p_config_doctor = config_sub.add_parser("doctor", help="validate config needed by scheduled daily NAV jobs")
    p_config_doctor.add_argument("--require-futu", action="store_true", help="require Futu OpenD settings and SDK importability")
    p_config_doctor.add_argument("--require-quality", action="store_true", help="require quality producer token and account scope")
    p_config_doctor.add_argument(
        "--require-secure-feishu",
        action="store_true",
        help="require systemd credentials for both Feishu application roles",
    )
    p_config_doctor.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_config_doctor.set_defaults(func=cmd_config_doctor)
    p_config_quality = config_sub.add_parser("quality-preflight", help="check quality token and account scope only")
    p_config_quality.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_config_quality.set_defaults(func=cmd_config_quality_preflight)
    p_config_futu = config_sub.add_parser("futu-preflight", help="check same-interpreter Futu SDK, lx/sy profiles, and OpenD login readiness")
    p_config_futu.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_config_futu.set_defaults(func=cmd_config_futu_preflight)

    p_quality = sp.add_parser("quality", help="read the last published data-quality status")
    quality_sub = p_quality.add_subparsers(dest="quality_cmd", required=True)
    p_quality_status = quality_sub.add_parser("status", help="read the last published quality artifact")
    p_quality_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_quality_status)
    p_quality_status.set_defaults(func=cmd_quality_status)
    p_quality_refresh = quality_sub.add_parser(
        "refresh",
        help="rebuild and atomically publish the local quality artifact",
    )
    p_quality_refresh.add_argument("--accounts", default=None, help="comma-separated account scope")
    p_quality_refresh.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_quality_refresh.set_defaults(func=cmd_quality_refresh)

    p_receipts = sp.add_parser("receipts", help="durable notification delivery")
    receipts_sub = p_receipts.add_subparsers(dest="receipts_cmd", required=True)
    p_receipts_dispatch = receipts_sub.add_parser(
        "dispatch",
        help="retry due NAV receipt outbox rows",
    )
    p_receipts_dispatch.add_argument("--limit", type=int, default=100)
    p_receipts_dispatch.add_argument("--confirm", action="store_true")
    p_receipts_dispatch.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="output JSON",
    )
    p_receipts_dispatch.set_defaults(func=cmd_receipts_dispatch)
    p_receipts_resolve = receipts_sub.add_parser(
        "resolve",
        help="explicitly resolve an unknown typed receipt delivery",
    )
    p_receipts_resolve.add_argument("--receipt-key", required=True)
    p_receipts_resolve.add_argument(
        "--decision",
        required=True,
        choices=("retry", "mark-sent"),
    )
    p_receipts_resolve.add_argument("--confirm", action="store_true")
    p_receipts_resolve.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS
    )
    p_receipts_resolve.set_defaults(func=cmd_receipts_resolve)

    p_events = sp.add_parser(
        "events",
        help="combined exact-resource Feishu Bitable event ingress",
    )
    events_sub = p_events.add_subparsers(dest="events_cmd", required=True)
    p_events_status = events_sub.add_parser(
        "status",
        help="show combined local/config readiness without a Feishu request",
    )
    p_events_status.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS
    )
    p_events_status.set_defaults(func=cmd_events_status)
    p_events_subscribe = events_sub.add_parser(
        "subscribe",
        help="create subscriptions for the configured Base documents",
    )
    p_events_subscribe.add_argument("--confirm", action="store_true")
    p_events_subscribe.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS
    )
    p_events_subscribe.set_defaults(func=cmd_events_subscribe)
    p_events_listen = events_sub.add_parser(
        "listen",
        help="run one long connection and both leased local workers",
    )
    p_events_listen.add_argument("--confirm", action="store_true")
    p_events_listen.add_argument("--poll-seconds", type=float, default=1.0)
    p_events_listen.add_argument("--limit", type=int, default=100)
    p_events_listen.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS
    )
    p_events_listen.set_defaults(func=cmd_events_listen)

    p_hold = sp.add_parser("holdings", help="list or validate holdings")
    p_hold.add_argument("--include-price", action="store_true", help="include price fields (may be slow)")
    p_hold.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
    p_hold.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_hold)
    p_hold.set_defaults(func=cmd_holdings)
    holdings_sub = p_hold.add_subparsers(dest="holdings_cmd")
    changes = holdings_sub.add_parser("changes", help="observe non-Futu holding changes without writing Feishu")
    changes_sub = changes.add_subparsers(dest="changes_cmd", required=True)
    for operation in ("init", "scan", "status"):
        command = changes_sub.add_parser(operation)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if operation != "status":
            command.add_argument("--apply", action="store_true")
            command.add_argument("--confirm", action="store_true")
        if operation == "init":
            command.add_argument("--rebuild", action="store_true", help="explicitly replace a baseline; old outbox preserved")
        command.set_defaults(func=cmd_holdings_changes)
    p_hold_reconcile = holdings_sub.add_parser(
        "reconcile",
        help="fresh-read and validate holdings without writes",
    )
    reconcile_scope = p_hold_reconcile.add_mutually_exclusive_group()
    reconcile_scope.add_argument("--account", default=argparse.SUPPRESS)
    reconcile_scope.add_argument("--record-id", default=None)
    reconcile_action = p_hold_reconcile.add_mutually_exclusive_group()
    reconcile_action.add_argument(
        "--notify",
        action="store_true",
        help="persist cases and queue discovery receipts; never write holdings",
    )
    reconcile_action.add_argument(
        "--apply",
        action="store_true",
        help="apply eligible missing fields for exactly one record",
    )
    p_hold_reconcile.add_argument("--confirm", action="store_true")
    p_hold_reconcile.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="output JSON",
    )
    p_hold_reconcile.set_defaults(func=cmd_holdings_reconcile)
    p_hold_cases = holdings_sub.add_parser("cases", help="list or show durable holdings cases")
    p_hold_cases.add_argument("--account", default=argparse.SUPPRESS)
    p_hold_cases.add_argument("--state", default=None)
    p_hold_cases.add_argument("--case-key", default=None)
    p_hold_cases.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_hold_cases.set_defaults(func=cmd_holdings_cases)

    p_hold_resolve = holdings_sub.add_parser("resolve", help="resolve one conflict case")
    p_hold_resolve.add_argument("--case-key", required=True)
    p_hold_resolve.add_argument(
        "--decision",
        required=True,
        choices=("accept-proposed", "keep-current"),
    )
    p_hold_resolve.add_argument("--reason", required=True)
    p_hold_resolve.add_argument("--confirm", action="store_true")
    p_hold_resolve.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_hold_resolve.set_defaults(func=cmd_holdings_resolve)

    p_hold_recover = holdings_sub.add_parser("recover", help="classify one uncertain apply")
    p_hold_recover.add_argument("--case-key", required=True)
    p_hold_recover.add_argument("--confirm", action="store_true")
    p_hold_recover.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_hold_recover.set_defaults(func=cmd_holdings_recover)

    p_hold_events = holdings_sub.add_parser(
        "events",
        help="exact-resource Feishu holdings event ingress",
    )
    hold_events_sub = p_hold_events.add_subparsers(
        dest="holdings_events_cmd",
        required=True,
    )
    p_hold_events_status = hold_events_sub.add_parser(
        "status",
        help="show local/config readiness without a Feishu request",
    )
    p_hold_events_status.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS
    )
    p_hold_events_status.set_defaults(func=cmd_holdings_events_status)
    p_hold_events_subscribe = hold_events_sub.add_parser(
        "subscribe",
        help="create the exact configured Base document event subscription",
    )
    p_hold_events_subscribe.add_argument("--confirm", action="store_true")
    p_hold_events_subscribe.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS
    )
    p_hold_events_subscribe.set_defaults(func=cmd_holdings_events_subscribe)
    p_hold_events_listen = hold_events_sub.add_parser(
        "listen",
        help="run the long connection and leased local worker",
    )
    p_hold_events_listen.add_argument("--confirm", action="store_true")
    p_hold_events_listen.add_argument("--poll-seconds", type=float, default=1.0)
    p_hold_events_listen.add_argument("--limit", type=int, default=100)
    p_hold_events_listen.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS
    )
    p_hold_events_listen.set_defaults(func=cmd_holdings_events_listen)

    p_cash = sp.add_parser("cash", help="show cash positions")
    p_cash.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
    p_cash.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_cash)
    p_cash.set_defaults(func=cmd_cash)

    p_futu = sp.add_parser("futu", help="Futu holdings synchronization")
    futu_sub = p_futu.add_subparsers(dest="futu_cmd", required=True)
    p_futu_accounts = futu_sub.add_parser(
        "accounts",
        help="read the OpenD account list needed for explicit account mapping",
    )
    p_futu_accounts.add_argument(
        "--market",
        required=True,
        choices=("US", "HK"),
        help="explicit Futu trade market context",
    )
    p_futu_accounts.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="output JSON",
    )
    p_futu_accounts.set_defaults(func=cmd_futu_accounts)
    p_futu_sync = futu_sub.add_parser("sync", help="observe Futu CASH; sync MMF and stock/ETF quantity + average cost")
    p_futu_sync.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
    p_futu_sync.add_argument("--dry-run", action="store_true", default=True, help="preview only (default)")
    p_futu_sync.add_argument("--write", dest="dry_run", action="store_false", help="write holdings changes")
    p_futu_sync.add_argument("--confirm", action="store_true", help="required with --write and empty-snapshot override")
    p_futu_sync.add_argument("--allow-empty-stock-snapshot", action="store_true", help="allow an empty eligible stock snapshot to zero existing Futu stocks")
    p_futu_sync.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_futu_sync)
    p_futu_sync.set_defaults(func=cmd_futu_sync)

    p_mmf_record = futu_sub.add_parser("mmf-record", help="confirm a Futu App MMF transfer receipt")
    p_mmf_reconcile = futu_sub.add_parser("mmf-reconcile", help="check or confirm OpenD settlement flows")
    for parser in (p_mmf_record, p_mmf_reconcile):
        parser.add_argument("--account", required=True)
        parser.add_argument("--snapshot-id", required=True)
        parser.add_argument("--receipt-id", required=True, help="Futu App receipt reference")
        parser.add_argument("--confirm", action="store_true", help="persist the reviewed evidence")
        parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        parser.set_defaults(func=cmd_futu_mmf_receipt)
    p_mmf_record.add_argument("--direction", required=True, choices=("subscription", "redemption"))
    p_mmf_record.add_argument("--currency", required=True, choices=("CNY", "HKD", "USD"))
    p_mmf_record.add_argument("--request-date", required=True, help="App request date, YYYY-MM-DD")
    p_mmf_record.add_argument("--cancelled", action="store_true", help="confirm cancellation and no remaining debit")
    p_mmf_record.add_argument("--amount", required=True)
    p_mmf_record.add_argument("--source-debit", required=True)
    p_mmf_record.add_argument("--target-credit", required=True)
    p_mmf_reconcile.add_argument("--clearing-date", required=True)
    p_mmf_reconcile.add_argument("--flow-id", action="append", default=[])

    p_mmf_publish = futu_sub.add_parser("mmf-publish", help="publish account evidence to the shared directory")
    p_mmf_publish.add_argument("--account", required=True)
    p_mmf_publish.add_argument("--confirm", action="store_true", help="publish the reviewed evidence")
    p_mmf_publish.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_mmf_publish.set_defaults(func=cmd_futu_mmf_publish)

    p_cash_flow = sp.add_parser("cash-flow", help="cash-flow ledger maintenance")
    cash_flow_sub = p_cash_flow.add_subparsers(dest="cash_flow_cmd", required=True)
    p_cash_flow_duplicates = cash_flow_sub.add_parser(
        "duplicates",
        help="fresh read-only audit of canonical cash-flow duplicate groups",
    )
    p_cash_flow_duplicates.add_argument(
        "--account",
        default=argparse.SUPPRESS,
        help="account to audit; defaults to all accounts",
    )
    p_cash_flow_duplicates.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="output JSON",
    )
    p_cash_flow_duplicates.set_defaults(func=cmd_cash_flow_duplicates)

    p_cash_flow_reconcile = cash_flow_sub.add_parser(
        "reconcile",
        help="fill generated fields for manually entered cash_flow rows",
    )
    p_cash_flow_reconcile.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to all accounts")
    p_cash_flow_reconcile.add_argument("--record-id", help="limit reconciliation to one Feishu cash_flow record")
    p_cash_flow_reconcile.add_argument("--exchange-rate", type=float, help="manual historical FX rate; requires single-record evidence")
    p_cash_flow_reconcile.add_argument("--rate-date", help="manual FX evidence date (must equal flow_date)")
    p_cash_flow_reconcile.add_argument("--rate-source", help="traceable manual FX evidence source")
    p_cash_flow_reconcile.add_argument("--apply", action="store_true", help="write derived fields back to Feishu")
    p_cash_flow_reconcile.add_argument("--confirm", action="store_true", help="required with --apply")
    p_cash_flow_reconcile.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_cash_flow_reconcile.set_defaults(func=cmd_cash_flow_reconcile)

    p_cash_flow_fx = cash_flow_sub.add_parser(
        "fx-evidence",
        help="manage local FX confirmation evidence",
    )
    cash_flow_fx_sub = p_cash_flow_fx.add_subparsers(
        dest="cash_flow_fx_cmd",
        required=True,
    )
    p_cash_flow_fx_import = cash_flow_fx_sub.add_parser(
        "import-legacy",
        help="idempotently import confirmations from an old effects database",
    )
    p_cash_flow_fx_import.add_argument("--legacy-db", default=None)
    p_cash_flow_fx_import.add_argument("--confirm", action="store_true")
    p_cash_flow_fx_import.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
    )
    p_cash_flow_fx_import.set_defaults(func=cmd_cash_flow_fx_import_legacy)

    p_cash_flow_review = cash_flow_sub.add_parser(
        "review",
        help="scan Feishu and show unresolved effects",
    )
    p_cash_flow_review.add_argument("--account", default=argparse.SUPPRESS)
    p_cash_flow_review.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_cash_flow_review.set_defaults(func=cmd_cash_flow_review)

    p_cash_flow_effects = cash_flow_sub.add_parser(
        "effects",
        help="durable cash-flow holding effect workflow",
    )
    cash_flow_effects_sub = p_cash_flow_effects.add_subparsers(
        dest="cash_flow_effects_cmd",
        required=True,
    )
    p_effects_init = cash_flow_effects_sub.add_parser(
        "init",
        help="initialize immutable SQLite workflow and CASH baselines",
    )
    p_effects_init.add_argument("--cutover-date", required=True)
    p_effects_init.add_argument("--confirm", action="store_true")
    p_effects_init.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_init.set_defaults(func=cmd_cash_flow_effects_init)

    p_effects_scan = cash_flow_effects_sub.add_parser(
        "scan",
        help="read Feishu, discover effects, and deliver durable receipts",
    )
    p_effects_scan.add_argument("--account", default=argparse.SUPPRESS)
    p_effects_scan.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_scan.set_defaults(func=cmd_cash_flow_effects_scan)

    p_effects_list = cash_flow_effects_sub.add_parser("list")
    p_effects_list.add_argument("--account", default=argparse.SUPPRESS)
    p_effects_list.add_argument("--all-versions", action="store_true")
    p_effects_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_list.set_defaults(func=cmd_cash_flow_effects_list)

    p_effects_show = cash_flow_effects_sub.add_parser("show")
    p_effects_show.add_argument("--effect-id", required=True)
    p_effects_show.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_show.set_defaults(func=cmd_cash_flow_effects_show)

    p_effects_preview = cash_flow_effects_sub.add_parser("preview")
    p_effects_preview.add_argument("--effect-id", required=True)
    p_effects_preview.add_argument(
        "--external-action",
        choices=(
            "accept_current",
            "restore",
            "apply_delta",
            "already_reflected",
        ),
    )
    p_effects_preview.add_argument("--futu-entry-ref")
    p_effects_preview.add_argument("--futu-posted-at")
    p_effects_preview.add_argument("--historical-apply", action="store_true")
    p_effects_preview.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_preview.set_defaults(func=cmd_cash_flow_effects_preview)

    p_effects_confirm = cash_flow_effects_sub.add_parser("confirm")
    p_effects_confirm.add_argument("--effect-id", required=True)
    p_effects_confirm.add_argument("--preview-hash", required=True)
    p_effects_confirm.add_argument(
        "--external-action",
        choices=(
            "accept_current",
            "restore",
            "apply_delta",
            "already_reflected",
        ),
    )
    p_effects_confirm.add_argument("--futu-entry-ref")
    p_effects_confirm.add_argument("--futu-posted-at")
    p_effects_confirm.add_argument("--historical-apply", action="store_true")
    p_effects_confirm.add_argument("--confirm", action="store_true")
    p_effects_confirm.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_confirm.set_defaults(func=cmd_cash_flow_effects_confirm)

    p_effects_record_only = cash_flow_effects_sub.add_parser("record-only")
    p_effects_record_only.add_argument("--effect-id", required=True)
    p_effects_record_only.add_argument("--confirm", action="store_true")
    p_effects_record_only.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_record_only.set_defaults(func=cmd_cash_flow_effects_record_only)

    p_effects_retry = cash_flow_effects_sub.add_parser("retry")
    p_effects_retry.add_argument("--effect-id", required=True)
    p_effects_retry.add_argument("--confirm", action="store_true")
    p_effects_retry.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_retry.set_defaults(func=cmd_cash_flow_effects_retry)

    p_effects_audit = cash_flow_effects_sub.add_parser("audit")
    p_effects_audit.add_argument("--account", required=True)
    p_effects_audit.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_audit.set_defaults(func=cmd_cash_flow_effects_audit)

    p_effects_recover = cash_flow_effects_sub.add_parser(
        "recover",
        help="deterministic SQLite receipt recovery for an applying cash_flow effect",
    )
    p_effects_recover.add_argument("--effect-id", required=True)
    p_effects_recover.add_argument("--apply", action="store_true", help="apply recovery transition (default dry-run)")
    p_effects_recover.add_argument("--confirm", action="store_true", help="required with --apply")
    p_effects_recover.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_recover.set_defaults(func=cmd_cash_flow_effects_recover)

    p_effects_resolve_legacy = cash_flow_effects_sub.add_parser(
        "resolve-legacy-applying",
        help="per-target audited manual resolution for legacy Feishu applying effects",
    )
    p_effects_resolve_legacy.add_argument("--effect-id", required=True)
    p_effects_resolve_legacy.add_argument(
        "--decision",
        required=True,
        choices=("mark_applied", "mark_stale", "mark_compensation_pending"),
    )
    p_effects_resolve_legacy.add_argument("--observed-snapshot-digest")
    p_effects_resolve_legacy.add_argument("--observed-balance")
    p_effects_resolve_legacy.add_argument("--reason", required=True)
    p_effects_resolve_legacy.add_argument("--dry-run", action="store_true", help="preview only (default unless --confirm)")
    p_effects_resolve_legacy.add_argument("--confirm", action="store_true", help="apply audited resolution")
    p_effects_resolve_legacy.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_resolve_legacy.set_defaults(func=cmd_cash_flow_effects_resolve_legacy_applying)

    p_effects_backup = cash_flow_effects_sub.add_parser(
        "backup",
        help="create a verified SQLite online backup without overwriting",
    )
    p_effects_backup.add_argument("--output", required=True)
    p_effects_backup.add_argument("--confirm", action="store_true")
    p_effects_backup.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_effects_backup.set_defaults(func=cmd_cash_flow_effects_backup)

    p_audit_timestamp = cash_flow_effects_sub.add_parser(
        "audit-timestamp", help="plan explicit timestamp-only completion recovery (no financial writes)",
    )
    p_audit_timestamp.add_argument("--account", required=True)
    p_audit_timestamp.add_argument("--plan-file", required=True)
    p_audit_timestamp.add_argument("--apply", action="store_true")
    p_audit_timestamp.add_argument("--confirm", action="store_true")
    p_audit_timestamp.add_argument("--backup")
    p_audit_timestamp.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_audit_timestamp.set_defaults(func=cmd_cash_flow_effects_audit_timestamp)

    p_compensation = sp.add_parser("compensation", help="inspect and retry durable compensation tasks")
    compensation_sub = p_compensation.add_subparsers(dest="compensation_cmd", required=True)
    p_compensation_list = compensation_sub.add_parser("list", help="list unresolved compensation tasks")
    p_compensation_list.add_argument("--include-resolved", action="store_true", help="include resolved tasks")
    p_compensation_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_compensation_list.set_defaults(func=cmd_compensation_list)
    p_compensation_retry = compensation_sub.add_parser("retry", help="retry one supported compensation task")
    p_compensation_retry.add_argument("--task-id", required=True, help="compensation task id")
    p_compensation_retry.add_argument("--confirm", action="store_true", help="required to apply target writes")
    p_compensation_retry.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_compensation_retry.set_defaults(func=cmd_compensation_retry)

    p_accounts = sp.add_parser("accounts", help="list discovered accounts")
    p_accounts.add_argument("--exclude-default", action="store_true", help="do not include the configured default account when it has no data")
    p_accounts.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_accounts)
    p_accounts.set_defaults(func=cmd_accounts)

    p_overview = sp.add_parser("overview", help="show read-only multi-account overview")
    p_overview.add_argument("--accounts", default=None, help="comma-separated accounts; defaults to discovered accounts")
    p_overview.add_argument("--timeout", type=int, default=30, help="price timeout seconds (default 30)")
    p_overview.add_argument("--details", action="store_true", help="include each account's full report payload")
    p_overview.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_overview)
    p_overview.set_defaults(func=cmd_overview)

    p_nav = sp.add_parser("nav", help="show latest nav or record today's nav")
    p_nav.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
    p_nav.add_argument("--days", type=int, default=30, help="history days to read (default 30)")
    p_nav.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_nav)
    p_nav.set_defaults(func=cmd_nav)
    nav_sub = p_nav.add_subparsers(dest="nav_cmd")
    p_nav_record = nav_sub.add_parser("record", help="calculate and record today's NAV; dry-run by default")
    add_nav_write_args(p_nav_record)
    add_service_args(p_nav_record)
    p_nav_record.set_defaults(func=cmd_nav_record)
    p_nav_duplicates = nav_sub.add_parser("duplicates", help="audit duplicate nav_history account/date rows")
    p_nav_duplicates.add_argument("--account", default=argparse.SUPPRESS, help="account to audit; defaults to all accounts")
    p_nav_duplicates.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_nav_duplicates)
    p_nav_duplicates.set_defaults(func=cmd_nav_duplicates)
    p_nav_evidence = nav_sub.add_parser(
        "evidence",
        help="prepare immutable NAV valuation evidence",
    )
    nav_evidence_sub = p_nav_evidence.add_subparsers(
        dest="nav_evidence_cmd",
        required=True,
    )
    p_nav_evidence_historical = nav_evidence_sub.add_parser(
        "prepare-historical",
        help="prepare one historical valuation artifact; preview by default",
    )
    p_nav_evidence_historical.add_argument("--account", required=True)
    p_nav_evidence_historical.add_argument("--nav-date", required=True)
    p_nav_evidence_historical.add_argument("--source-run-id", required=True)
    p_nav_evidence_historical.add_argument(
        "--expected-holdings-digest", required=True
    )
    p_nav_evidence_historical.add_argument(
        "--expected-cash-flow-fingerprint", required=True
    )
    p_nav_evidence_historical.add_argument(
        "--source-effect-store-revision", required=True
    )
    p_nav_evidence_historical.add_argument("--valuation-as-of", required=True)
    p_nav_evidence_historical.add_argument("--usdcny", required=True)
    p_nav_evidence_historical.add_argument("--hkdcny", required=True)
    p_nav_evidence_historical.add_argument(
        "--write", action="store_true", help="persist the prepared artifact"
    )
    p_nav_evidence_historical.add_argument("--confirm", action="store_true")
    p_nav_evidence_historical.add_argument("--expected-digest")
    p_nav_evidence_historical.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS
    )
    p_nav_evidence_historical.set_defaults(
        func=cmd_nav_evidence_prepare_historical
    )

    p_positions = sp.add_parser("positions", help="position analytics")
    positions_sub = p_positions.add_subparsers(dest="positions_cmd", required=True)
    p_positions_distribution = positions_sub.add_parser("distribution", help="show position distribution by type, broker, currency, or asset")
    p_positions_distribution.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
    p_positions_distribution.add_argument("--accounts", default=None, help="comma-separated accounts to merge; overrides --account")
    p_positions_distribution.add_argument("--by-asset", action="store_true", help="group distribution by asset code across accounts")
    p_positions_distribution.add_argument("--group-cash", action="store_true", help="group by asset and collapse cash/MMF into one 现金及等价物 row")
    p_positions_distribution.add_argument("--no-value", action="store_true", help="hide market value fields; show quantities only")
    p_positions_distribution.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_positions_distribution)
    p_positions_distribution.set_defaults(func=cmd_positions_distribution)

    p_distribution = sp.add_parser("distribution", help="shortcut for positions distribution")
    p_distribution.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
    p_distribution.add_argument("--accounts", default=None, help="comma-separated accounts to merge; overrides --account")
    p_distribution.add_argument("--by-asset", action="store_true", help="group distribution by asset code across accounts")
    p_distribution.add_argument("--group-cash", action="store_true", help="group by asset and collapse cash/MMF into one 现金及等价物 row")
    p_distribution.add_argument("--no-value", action="store_true", help="hide market value fields; show quantities only")
    p_distribution.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_distribution)
    p_distribution.set_defaults(func=cmd_positions_distribution)

    p_rep = sp.add_parser("report", help="preview report data (read-only; not the official daily entry)")
    p_rep.add_argument("type", choices=["daily", "monthly", "yearly"], help="report type")
    p_rep.add_argument("--preview", action="store_true", help="acknowledge this command is preview-only")
    p_rep.add_argument("--timeout", type=int, default=30, help="price timeout seconds (default 30)")
    p_rep.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
    p_rep.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    add_service_args(p_rep)
    p_rep.set_defaults(func=cmd_report)

    p_init_nav = sp.add_parser("init-nav", help="initialize first nav_history row for a new account")
    p_init_nav.add_argument("--date", default=None, help="nav date (YYYY-MM-DD); defaults to today")
    p_init_nav.add_argument("--timeout", type=int, default=30, help="price timeout seconds (default 30)")
    p_init_nav.add_argument("--dry-run", action="store_true", default=True, help="preview only (default)")
    p_init_nav.add_argument("--write", dest="dry_run", action="store_false", help="actually write nav_history")
    p_init_nav.add_argument("--confirm", action="store_true", help="required with --write")
    p_init_nav.add_argument("--use-bulk-persist", action="store_true", help="use nav_history bulk upsert path")
    p_init_nav.add_argument("--account", default=argparse.SUPPRESS, help="account to operate on; defaults to config/PORTFOLIO_ACCOUNT")
    p_init_nav.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_init_nav.set_defaults(func=cmd_init_nav)

    p_storage = sp.add_parser("storage", help="SQLite primary storage initialization, export, backup, and restore")
    storage_sub = p_storage.add_subparsers(dest="storage_cmd", required=True)

    p_storage_init = storage_sub.add_parser("init", help="initialize empty SQLite primary and workflow databases")
    p_storage_init.add_argument("--backend", required=True, choices=["sqlite"], help="storage backend to initialize")
    p_storage_init.add_argument("--cutover-date", required=True, help="immutable cash-flow effects cutover date (YYYY-MM-DD)")
    p_storage_init.add_argument("--confirm", action="store_true", help="execute initialization (preview by default)")
    p_storage_init.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_init.set_defaults(func=cmd_storage_init)

    p_storage_export = storage_sub.add_parser("export-readonly", help="export a verified read-only portfolio.sqlite3 snapshot")
    p_storage_export.add_argument("--out", required=True, help="destination .sqlite3 path (must not exist)")
    p_storage_export.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_export.set_defaults(func=cmd_storage_export_readonly)

    p_storage_backup = storage_sub.add_parser("backup", help="create a host-quiesced consistent recovery set")
    p_storage_backup.add_argument("--mode", required=True, choices=["consistent-recovery"], help="backup mode")
    p_storage_backup.add_argument("--out", required=True, help="destination directory (must be empty or absent)")
    p_storage_backup.add_argument(
        "--quiesce-mode",
        default="maintenance",
        choices=["maintenance", "online"],
        help="quiesce mode (maintenance in PR-2; online requires PR-5 API quiesce)",
    )
    p_storage_backup.add_argument(
        "--timeout",
        type=_parse_finite_non_negative_float,
        default=30.0,
        help="finite non-negative seconds to wait for host-quiesce.lock LOCK_EX",
    )
    p_storage_backup.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_backup.set_defaults(func=cmd_storage_backup)

    p_storage_restore = storage_sub.add_parser("restore", help="verify or restore a consistent recovery set into an empty directory")
    p_storage_restore.add_argument("--from", dest="from_dir", required=True, help="source consistent-recovery directory")
    p_storage_restore.add_argument("--target-data-dir", required=True, help="empty target data directory")
    restore_mode = p_storage_restore.add_mutually_exclusive_group()
    restore_mode.add_argument("--verify-only", action="store_true", default=True, help="verify recovery set without writing (default)")
    restore_mode.add_argument("--apply", action="store_true", help="restore into empty target directory (requires --confirm)")
    p_storage_restore.add_argument("--confirm", action="store_true", help="required with --apply")
    p_storage_restore.add_argument(
        "--expected-manifest-sha256",
        default=None,
        help="optional independently stored SHA-256 of manifest.json to detect full manifest rewrite",
    )
    p_storage_restore.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_restore.set_defaults(func=cmd_storage_restore)

    p_storage_audit = storage_sub.add_parser("audit-feishu", help="Phase 0: audit Feishu tables & local workflow state before SQLite migration")
    p_storage_audit.add_argument("--export-dir", default=None, help="optional empty/new directory to write static raw Feishu export")
    p_storage_audit.add_argument("--from-export-dir", default=None, help="audit an existing static export directory instead of live Feishu")
    p_storage_audit.add_argument("--data-dir", default=None, help="local PM data directory for workflow state audit")
    p_storage_audit.add_argument("--effects-db", default=None, help="explicit path to cash_flow_effects.sqlite3")
    p_storage_audit.add_argument("--no-transactions", action="store_true", help="skip optional transactions archive table")
    p_storage_audit.add_argument("--skip-workflow-audit", action="store_true", help="skip local workflow/compensation audit")
    p_storage_audit.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_audit.set_defaults(func=cmd_storage_audit_feishu)

    p_storage_import = storage_sub.add_parser("import-feishu", help="Phase 1: lossless single-transaction import from Feishu to fresh SQLite")
    p_storage_import.add_argument("--target", required=True, help="destination staging .sqlite3 path (must not exist)")
    p_storage_import.add_argument("--from-export-dir", default=None, help="import from static export directory instead of live Feishu")
    p_storage_import.add_argument("--data-dir", default=None, help="local PM data directory")
    p_storage_import.add_argument("--effects-db", default=None, help="explicit path to cash_flow_effects.sqlite3")
    p_storage_import.add_argument("--no-transactions", action="store_true", help="skip optional transactions archive table")
    p_storage_import.add_argument(
        "--skip-workflow-audit",
        action="store_true",
        help="skip local workflow/compensation audit (diagnostic --dry-run preview only; rejected with --apply)",
    )
    import_mode = p_storage_import.add_mutually_exclusive_group()
    import_mode.add_argument("--dry-run", action="store_true", default=True, help="preview only (default)")
    import_mode.add_argument("--apply", action="store_true", help="write SQLite staging database (requires --confirm)")
    p_storage_import.add_argument("--confirm", action="store_true", help="required with --apply")
    p_storage_import.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_import.set_defaults(func=cmd_storage_import_feishu)

    p_storage_parity = storage_sub.add_parser("parity-check", help="Phase 2: L1 static data + shadow scan + L2 13-route OM HTTP parity")
    p_storage_parity.add_argument("--sqlite", required=True, help="path to staged SQLite database")
    p_storage_parity.add_argument("--accounts", default=None, help="comma-separated nav.accounts subset (default: configured NAV scope)")
    p_storage_parity.add_argument("--as-of-month", default=None, help="YYYY-MM month for capital-facts parity")
    p_storage_parity.add_argument("--from-export-dir", default=None, help="static export directory (L1-only comparison)")
    p_storage_parity.add_argument("--data-dir", default=None, help="local PM data directory")
    p_storage_parity.add_argument("--effects-db", default=None, help="explicit path to cash_flow_effects.sqlite3")
    p_storage_parity.add_argument("--operation-db", default=None, help="explicit path to pm_operation_state.sqlite3")
    p_storage_parity.add_argument("--existing-nav-date", default=None, help="existing final NAV date (YYYY-MM-DD) for Scenario A")
    p_storage_parity.add_argument("--nav-date", default=None, help="calculable trading date (YYYY-MM-DD) for Scenario B")
    p_storage_parity.add_argument("--shadow-effects-out", default=None, help="new isolated output path to publish verified shadow cash_flow_effects.sqlite3")
    p_storage_parity.add_argument("--skip-l2", action="store_true", help="skip L2 HTTP & daily-job parity")
    p_storage_parity.add_argument("--skip-shadow", action="store_true", help="skip Phase 1 shadow scan parity")
    p_storage_parity.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_parity.set_defaults(func=cmd_storage_parity_check)

    p_storage_cutover = storage_sub.add_parser("cutover-baseline", help="Phase 3: capture dual-baseline under LOCK_EX & run isolated T0 rehearsal")
    p_storage_cutover.add_argument("--recovery-dir", required=True, help="empty/new output directory for immutable pre-cutover recovery set")
    p_storage_cutover.add_argument("--out", required=True, help="output path for cutover_baseline.json (must not exist)")
    p_storage_cutover.add_argument("--data-dir", default=None, help="live PM data directory")
    p_storage_cutover.add_argument("--quiesce-mode", default="maintenance", choices=["maintenance", "online"])
    p_storage_cutover.add_argument(
        "--timeout",
        type=_parse_finite_non_negative_float,
        default=30.0,
        help="finite non-negative seconds to wait for host-quiesce.lock LOCK_EX",
    )
    p_storage_cutover.add_argument("--shadow-effects-db", default=None, help="required independent Phase 1/2 shadow cash_flow_effects.sqlite3 for lag check")
    p_storage_cutover.add_argument("--rehearsal-accounts", default=None, help="required comma-separated accounts for mandatory isolated T0 daily-job dry-run")
    p_storage_cutover.add_argument("--rehearsal-nav-date", default=None, help="target nav_date (YYYY-MM-DD) for isolated T0 rehearsal")
    p_storage_cutover.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_cutover.set_defaults(func=cmd_storage_cutover_baseline)

    p_storage_verify_t0 = storage_sub.add_parser("verify-t0", help="Phase 3: pure-filesystem T0 pre-unfreeze baseline verification")
    p_storage_verify_t0.add_argument("--baseline", required=True, help="path to cutover_baseline.json")
    p_storage_verify_t0.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_verify_t0.set_defaults(func=cmd_storage_verify_t0)

    p_storage_diff = storage_sub.add_parser("diff-baseline", help="Phase 4: three-DB row-level diff against immutable cutover recovery set (T1 only)")
    p_storage_diff.add_argument("--baseline", required=True, help="path to cutover_baseline.json")
    p_storage_diff.add_argument("--data-dir", default=None, help="override live data directory (defaults to baseline live_target_snapshot.data_dir)")
    p_storage_diff.add_argument(
        "--timeout",
        type=_parse_finite_non_negative_float,
        default=30.0,
        help="finite non-negative seconds to wait for host-quiesce.lock LOCK_EX when snapshotting live DBs",
    )
    p_storage_diff.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_storage_diff.set_defaults(func=cmd_storage_diff_baseline)

    service = sp.add_parser("service", help="controlled deployment operations")
    service_commands = service.add_subparsers(dest="service_operation", required=True)
    upgrade = service_commands.add_parser("upgrade", help="preview or activate a prepared Linux release")
    upgrade.add_argument("arguments", nargs=argparse.REMAINDER)

    p_web = sp.add_parser("web", help="Mino Web management commands")
    web_sub = p_web.add_subparsers(dest="web_cmd", required=True)
    p_web_auth = web_sub.add_parser("auth", help="manage Mino Web authentication credentials")
    web_auth_sub = p_web_auth.add_subparsers(dest="web_auth_cmd", required=True)
    p_web_auth_init = web_auth_sub.add_parser("init", help="initialize Mino Web login account in auth.sqlite3")
    p_web_auth_init.add_argument("--username", default="user", help="login username (default: user)")
    p_web_auth_init.add_argument("--state-dir", default=None, help="override web state directory")
    p_web_auth_init.add_argument("--config", default=None, help="optional config.yaml path")
    p_web_auth_init.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_web_auth_init.set_defaults(func=cmd_web_auth_init)

    return p


def cmd_web_auth_init(args) -> int:
    """Interactively initialize Mino Web credentials without importing heavy PM modules."""
    import getpass

    from src.web.auth import AuthStore
    from src.web.config import load_web_settings

    as_json = bool(getattr(args, "json", False))
    try:
        config_arg = Path(args.config).expanduser() if getattr(args, "config", None) else None
        env = dict(os.environ)
        if getattr(args, "state_dir", None):
            env["PM_WEB_STATE_DIR"] = str(args.state_dir)
        settings = load_web_settings(config_arg, environ=env, repo_root=REPO_ROOT)
        auth_path = settings.auth_db_path

        password = getpass.getpass("设置初始密码：")
        confirmation = getpass.getpass("再次输入密码：")
        if password != confirmation:
            raise ValueError("两次输入的密码不一致")

        AuthStore.initialize(auth_path, password, username=args.username)
    except Exception as exc:
        if as_json:
            _dump({"success": False, "error": str(exc)}, True)
        else:
            print(f"初始化失败: {exc}", file=sys.stderr)
        return 1

    if as_json:
        _dump(
            {
                "success": True,
                "username": args.username,
                "auth_db_path": str(auth_path),
            },
            True,
        )
    else:
        print(f"账号 {args.username} 已初始化；密码以 scrypt-v1 加盐哈希保存。")
    return 0


def main(argv=None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:2] == ["service", "upgrade"]:
        from src.maintenance.release_upgrade import cli

        return cli(arguments[2:])
    logging.basicConfig(level=logging.INFO)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _exit_code(args.func(args))
    except Exception as exc:
        from src.service.client import PortfolioServiceError

        if isinstance(exc, PortfolioServiceError):
            if bool(getattr(args, "json", False)):
                _dump({"success": False, "error": str(exc)}, True)
                return 1
            raise SystemExit(str(exc)) from exc
        raise
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
