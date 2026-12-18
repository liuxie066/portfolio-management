#!/usr/bin/env python3
"""Standalone CLI for Feishu -> SQLite migration, parity, cutover baseline, and diff-baseline."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.maintenance.sqlite_migration import (  # noqa: E402
    audit_feishu_for_migration,
    diff_baseline,
    import_feishu_to_sqlite,
    prepare_cutover_baseline,
    run_parity_check,
    verify_cutover_t0_baseline,
)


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


def _parse_csv_accounts(raw: Optional[str]) -> Optional[list[str]]:
    if raw is None:
        return None
    items = [part.strip().lower() for part in str(raw).split(",") if part.strip()]
    return items


def _dump(payload: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _error_payload(exc: Exception) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "success": False,
        "code": getattr(exc, "code", None) or type(exc).__name__,
        "error": str(exc),
    }
    details = getattr(exc, "details", None)
    if isinstance(details, dict) and details:
        payload["details"] = details
    return payload


def cmd_audit_feishu(args: argparse.Namespace) -> dict[str, Any]:
    try:
        res = audit_feishu_for_migration(
            from_export_dir=args.from_export_dir,
            export_dir=args.export_dir,
            include_transactions=not bool(args.no_transactions),
            data_dir=args.data_dir,
            effects_db_path=args.effects_db,
            check_local_workflow=not bool(args.skip_workflow_audit),
        )
    except Exception as exc:
        res = _error_payload(exc)
    _dump(res, bool(getattr(args, "json", True)))
    return res


def cmd_import_feishu(args: argparse.Namespace) -> dict[str, Any]:
    dry_run = not bool(args.apply)
    try:
        res = import_feishu_to_sqlite(
            target_path=args.target,
            from_export_dir=args.from_export_dir,
            include_transactions=not bool(args.no_transactions),
            dry_run=dry_run,
            confirm=bool(args.confirm),
            data_dir=args.data_dir,
            effects_db_path=args.effects_db,
            check_local_workflow=not bool(args.skip_workflow_audit),
        )
    except Exception as exc:
        res = _error_payload(exc)
    _dump(res, bool(getattr(args, "json", True)))
    return res


def cmd_parity_check(args: argparse.Namespace) -> dict[str, Any]:
    try:
        res = run_parity_check(
            sqlite_path=args.sqlite,
            from_export_dir=args.from_export_dir,
            accounts=_parse_csv_accounts(args.accounts),
            as_of_month=args.as_of_month,
            data_dir=args.data_dir,
            effects_db_path=args.effects_db,
            operation_db_path=args.operation_db,
            existing_nav_date=args.existing_nav_date,
            calculable_nav_date=args.nav_date,
            include_l2=not bool(args.skip_l2),
            include_shadow=not bool(args.skip_shadow),
            out_sqlite_shadow_effects_path=args.shadow_effects_out,
        )
    except Exception as exc:
        res = _error_payload(exc)
    _dump(res, bool(getattr(args, "json", True)))
    return res


def cmd_cutover_baseline(args: argparse.Namespace) -> dict[str, Any]:
    try:
        res = prepare_cutover_baseline(
            recovery_dir=args.recovery_dir,
            baseline_out=args.out,
            data_dir=args.data_dir,
            quiesce_mode=args.quiesce_mode,
            timeout=float(args.timeout),
            shadow_effects_db_path=args.shadow_effects_db,
            rehearsal_accounts=_parse_csv_accounts(args.rehearsal_accounts),
            rehearsal_nav_date=args.rehearsal_nav_date,
        )
    except Exception as exc:
        res = _error_payload(exc)
    _dump(res, bool(getattr(args, "json", True)))
    return res


def cmd_verify_t0(args: argparse.Namespace) -> dict[str, Any]:
    try:
        res = verify_cutover_t0_baseline(args.baseline)
    except Exception as exc:
        res = _error_payload(exc)
    _dump(res, bool(getattr(args, "json", True)))
    return res


def cmd_diff_baseline(args: argparse.Namespace) -> dict[str, Any]:
    try:
        res = diff_baseline(
            baseline_path=args.baseline,
            data_dir=args.data_dir,
            timeout=float(args.timeout),
        )
    except Exception as exc:
        res = _error_payload(exc)
    _dump(res, bool(getattr(args, "json", True)))
    return res


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_feishu_to_sqlite.py",
        description="Feishu -> SQLite offline migration, parity, cutover baseline, and diff-baseline tool",
    )
    parser.add_argument("--json", action="store_true", default=True, help="output JSON")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_audit = sub.add_parser("audit-feishu", help="Phase 0: audit Feishu tables & local workflow state")
    p_audit.add_argument("--export-dir", default=None, help="optional empty/new directory to write static raw export")
    p_audit.add_argument("--from-export-dir", default=None, help="audit an existing static export directory instead of live Feishu")
    p_audit.add_argument("--data-dir", default=None, help="local PM data directory for workflow state audit")
    p_audit.add_argument("--effects-db", default=None, help="explicit path to cash_flow_effects.sqlite3")
    p_audit.add_argument("--no-transactions", action="store_true", help="skip optional transactions archive table")
    p_audit.add_argument("--skip-workflow-audit", action="store_true", help="skip local workflow/compensation audit")
    p_audit.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_audit.set_defaults(func=cmd_audit_feishu)

    p_import = sub.add_parser("import-feishu", help="Phase 1: lossless single-transaction import to fresh SQLite")
    p_import.add_argument("--target", required=True, help="destination staging .sqlite3 path (must not exist)")
    p_import.add_argument("--from-export-dir", default=None, help="import from static export directory instead of live Feishu")
    p_import.add_argument("--data-dir", default=None, help="local PM data directory")
    p_import.add_argument("--effects-db", default=None, help="explicit path to cash_flow_effects.sqlite3")
    p_import.add_argument("--no-transactions", action="store_true", help="skip optional transactions archive table")
    p_import.add_argument(
        "--skip-workflow-audit",
        action="store_true",
        help="skip local workflow/compensation audit (diagnostic --dry-run preview only; rejected with --apply)",
    )
    mode = p_import.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="preview only (default)")
    mode.add_argument("--apply", action="store_true", help="write SQLite database (requires --confirm)")
    p_import.add_argument("--confirm", action="store_true", help="required with --apply")
    p_import.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_import.set_defaults(func=cmd_import_feishu)

    p_parity = sub.add_parser("parity-check", help="Phase 2: L1 static + shadow scan + L2 13-route OM HTTP parity")
    p_parity.add_argument("--sqlite", required=True, help="path to staged SQLite database")
    p_parity.add_argument("--accounts", default=None, help="comma-separated nav.accounts subset (default: configured NAV scope)")
    p_parity.add_argument("--as-of-month", default=None, help="YYYY-MM month for capital-facts parity")
    p_parity.add_argument("--from-export-dir", default=None, help="static export directory (L1-only comparison)")
    p_parity.add_argument("--data-dir", default=None, help="local PM data directory")
    p_parity.add_argument("--effects-db", default=None, help="explicit path to cash_flow_effects.sqlite3")
    p_parity.add_argument("--operation-db", default=None, help="explicit path to pm_operation_state.sqlite3")
    p_parity.add_argument("--existing-nav-date", default=None, help="existing final NAV date (YYYY-MM-DD) for Scenario A")
    p_parity.add_argument("--nav-date", default=None, help="calculable trading date (YYYY-MM-DD) for Scenario B")
    p_parity.add_argument("--shadow-effects-out", default=None, help="new isolated output path to publish verified shadow cash_flow_effects.sqlite3")
    p_parity.add_argument("--skip-l2", action="store_true", help="skip L2 HTTP & daily-job parity")
    p_parity.add_argument("--skip-shadow", action="store_true", help="skip Phase 1 shadow scan parity")
    p_parity.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_parity.set_defaults(func=cmd_parity_check)

    p_cutover = sub.add_parser("cutover-baseline", help="Phase 3: capture dual-baseline under LOCK_EX & run isolated T0 rehearsal")
    p_cutover.add_argument("--recovery-dir", required=True, help="empty/new output directory for immutable pre-cutover recovery set")
    p_cutover.add_argument("--out", required=True, help="output path for cutover_baseline.json (must not exist)")
    p_cutover.add_argument("--data-dir", default=None, help="live PM data directory")
    p_cutover.add_argument("--quiesce-mode", default="maintenance", choices=["maintenance", "online"])
    p_cutover.add_argument("--timeout", type=_parse_finite_non_negative_float, default=30.0)
    p_cutover.add_argument("--shadow-effects-db", default=None, help="required independent Phase 1/2 shadow cash_flow_effects.sqlite3 for lag check")
    p_cutover.add_argument("--rehearsal-accounts", default=None, help="required comma-separated accounts for mandatory isolated T0 daily-job dry-run")
    p_cutover.add_argument("--rehearsal-nav-date", default=None, help="target nav_date (YYYY-MM-DD) for isolated T0 rehearsal")
    p_cutover.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_cutover.set_defaults(func=cmd_cutover_baseline)

    p_verify_t0 = sub.add_parser("verify-t0", help="Phase 3: pure-filesystem T0 pre-unfreeze baseline verification")
    p_verify_t0.add_argument("--baseline", required=True, help="path to cutover_baseline.json")
    p_verify_t0.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_verify_t0.set_defaults(func=cmd_verify_t0)

    p_diff = sub.add_parser("diff-baseline", help="Phase 4: three-DB row-level diff against immutable cutover recovery set (T1 only)")
    p_diff.add_argument("--baseline", required=True, help="path to cutover_baseline.json")
    p_diff.add_argument("--data-dir", default=None, help="override live data directory (defaults to baseline live_target_snapshot.data_dir)")
    p_diff.add_argument("--timeout", type=_parse_finite_non_negative_float, default=30.0)
    p_diff.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="output JSON")
    p_diff.set_defaults(func=cmd_diff_baseline)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = args.func(args)
    return 0 if isinstance(result, dict) and result.get("success") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
