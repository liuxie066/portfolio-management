"""SQLite primary backup, read-only export, consistent recovery restore, and cold-start init."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import date
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from typing import Any, Callable, Dict, Iterator, Mapping, Optional
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from src import config
from src.app.futu_mmf_shared import mmf_shared_configured
from src.app.futu_sync_evidence import futu_holdings_digest_matches
from src.app.nav_valuation_evidence_service import NavValuationEvidenceStore
from src.process_lock import host_quiesce_exclusive, validate_quiesce_timeout
from src.service.auth import BackupQuiesceCoordinator
from src.service.bind import is_loopback_host

from .connection import utc_now_iso
from .migrations import verify_schema_readonly
from .repositories.holdings import _convert_raw_holdings, _row_to_raw_holding_record
from .schema import SCHEMA_TABLES
from .storage import SqliteStorage


MANIFEST_VERSION = "pm.consistent_recovery.v1"
REQUIRED_RECOVERY_DBS = (
    "portfolio.sqlite3",
    "cash_flow_effects.sqlite3",
    "pm_operation_state.sqlite3",
)
KNOWN_EFFECT_KINDS = frozenset({
    "cash_flow",
    "cash_holding_external_change",
    "broker_cash_reconciliation",
})
REQUIRED_OPERATION_TABLES = frozenset({
    "operation_meta",
    "futu_mmf_transfer_observations",
    "futu_mmf_settlement_flows",
    "futu_refresh_inbox",
    "agent_name_operations",
    "cash_flow_fx_confirmations",
    "nav_receipt_outbox",
    "holding_reconciliation_cases",
    "holding_reconciliation_events",
    "holding_event_inbox",
    "cash_flow_event_inbox",
    "operation_receipt_outbox",
    "holding_change_monitor",
    "holding_change_observations",
})
REQUIRED_OPERATION_INDEXES = frozenset({
    "idx_futu_refresh_due",
    "idx_operation_fx_confirmation_record",
    "idx_nav_receipt_outbox_due",
    "idx_holding_cases_scope",
    "idx_holding_cases_record_field",
    "idx_holding_case_events",
    "idx_holding_event_inbox_due",
    "idx_cash_flow_event_inbox_due",
    "idx_operation_receipt_due",
})
REQUIRED_EFFECTS_TABLES = frozenset({
    "effect_meta",
    "cash_flow_effects",
    "cash_flow_effect_events",
    "cash_flow_scan_runs",
    "cash_holding_fingerprints",
    "cash_flow_fx_confirmations",
    "cash_flow_effect_receipts",
})
REQUIRED_EFFECTS_INDEXES = frozenset({
    "idx_cash_flow_effects_latest",
    "idx_cash_flow_effects_account",
    "idx_cash_flow_fx_confirmations_record",
})
PORTFOLIO_BUSINESS_TABLES = tuple(
    t for t in SCHEMA_TABLES if t not in {"schema_migrations", "db_meta"}
)
EFFECTS_DATA_TABLES = tuple(sorted(REQUIRED_EFFECTS_TABLES - {"effect_meta"}))
OPERATION_DATA_TABLES = tuple(sorted(REQUIRED_OPERATION_TABLES - {"operation_meta"}))
COLD_START_FORBIDDEN_ARTIFACTS = (
    "compensation_tasks.jsonl",
    "futu_sync_receipts",
    "nav_valuation_evidence",
    "holdings_snapshot",
    "nav_repair",
    "quality",
)


def _find_leftover_cold_start_artifacts(
    data_dir: Path,
    *,
    check_db_sidecars: tuple[Path, ...] = (),
) -> list[str]:
    """Detect leftover ledger queues, evidence, snapshots, or orphan SQLite sidecars."""
    found: set[str] = set()
    for name in COLD_START_FORBIDDEN_ARTIFACTS:
        candidate = data_dir / name
        if candidate.exists() or candidate.is_symlink():
            found.add(name)
    if data_dir.is_dir():
        for entry in data_dir.iterdir():
            if entry.name.startswith("compensation_tasks") and ".jsonl" in entry.name:
                found.add(entry.name)
    for db_path in check_db_sidecars:
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists() or sidecar.is_symlink():
                found.add(sidecar.name)
    return sorted(found)


def _extract_nav_receipt_valuation_refs(
    op_conn: sqlite3.Connection,
) -> list[tuple[str, str, str, str, Optional[str]]]:
    """Extract all persisted valuation_ref pointers from nav_receipt_outbox rows."""
    refs: list[tuple[str, str, str, str, Optional[str]]] = []
    rows = op_conn.execute(
        "SELECT receipt_key, payload_json FROM nav_receipt_outbox ORDER BY receipt_key ASC"
    ).fetchall()
    for row in rows:
        receipt_key = str(row["receipt_key"] or "").strip()
        raw_payload = str(row["payload_json"] or "").strip()
        try:
            payload = json.loads(raw_payload)
            if not isinstance(payload, dict):
                raise ValueError("payload_json must be a JSON object")
        except (json.JSONDecodeError, ValueError) as exc:
            raise RecoveryVerificationError(
                f"corrupt nav_receipt_outbox.payload_json for {receipt_key}: {exc}",
                code="INTEGRITY_CHECK_FAILED",
            ) from exc

        top_date = str(payload.get("date") or "").strip()
        top_account = str(payload.get("account") or "").strip()
        top_val_ref = payload.get("valuation_ref")
        if top_val_ref not in (None, ""):
            refs.append((
                receipt_key,
                top_account,
                top_date,
                str(top_val_ref),
                (
                    str(payload.get("valuation_evidence_digest"))
                    if payload.get("valuation_evidence_digest") not in (None, "")
                    else None
                ),
            ))

        items = payload.get("items")
        if items is None:
            continue
        if not isinstance(items, list):
            raise RecoveryVerificationError(
                f"corrupt nav_receipt_outbox.payload_json items for {receipt_key}: expected list",
                code="INTEGRITY_CHECK_FAILED",
            )
        for item in items:
            if not isinstance(item, Mapping):
                continue
            item_account = str(item.get("account") or top_account).strip()
            item_date = str(item.get("date") or top_date).strip()
            seen_for_item: set[str] = set()
            item_val_ref = item.get("valuation_ref")
            if item_val_ref not in (None, ""):
                ref_str = str(item_val_ref)
                seen_for_item.add(ref_str)
                refs.append((
                    receipt_key,
                    item_account,
                    item_date,
                    ref_str,
                    (
                        str(item.get("valuation_evidence_digest"))
                        if item.get("valuation_evidence_digest") not in (None, "")
                        else None
                    ),
                ))
            details_obj = item.get("details")
            if isinstance(details_obj, Mapping):
                finality = details_obj.get("finality")
                if isinstance(finality, Mapping):
                    provenance = finality.get("provenance")
                    if isinstance(provenance, Mapping):
                        nested_ref = provenance.get("valuation_ref")
                        if nested_ref not in (None, "") and str(nested_ref) not in seen_for_item:
                            refs.append((
                                receipt_key,
                                item_account,
                                item_date,
                                str(nested_ref),
                                None,
                            ))
    return refs


def _is_sha256_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(ch in "0123456789abcdef" for ch in value.lower())


class BackupQuiesceError(RuntimeError):
    """Raised when backup quiesce mode is unavailable or cannot be acquired."""

    def __init__(self, message: str, *, code: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class RecoveryVerificationError(RuntimeError):
    """Fail-closed error raised when a recovery set fails consistency or integrity checks."""

    def __init__(self, message: str, *, code: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _sqlite_backup_file(source_path: Path, dest_path: Path) -> None:
    """Copy a SQLite DB using sqlite3.Connection.backup() and close both handles in finally."""
    if not source_path.exists():
        raise RecoveryVerificationError(
            f"required SQLite database is missing: {source_path}",
            code="MISSING_RECOVERY_ARTIFACT",
        )
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(dest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    try:
        src_conn = sqlite3.connect(source_path, timeout=10)
        dst_conn = sqlite3.connect(dest_path, timeout=10)
        src_conn.backup(dst_conn)
        # Convert the standalone backup copy out of WAL header mode so subsequent
        # `?mode=ro` verifications never need to create a `-shm` file.
        dst_conn.execute("PRAGMA journal_mode = DELETE")
        dst_conn.commit()
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
    os.chmod(dest_path, 0o600)


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        f"{db_path.resolve().as_uri()}?mode=ro",
        uri=True,
        timeout=10,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _verify_sqlite_pragmas(conn: sqlite3.Connection, label: str) -> None:
    integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
    if integrity != ["ok"]:
        raise RecoveryVerificationError(
            f"{label} integrity_check failed: {integrity}",
            code="INTEGRITY_CHECK_FAILED",
        )
    fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_violations:
        raise RecoveryVerificationError(
            f"{label} foreign_key_check failed with {len(fk_violations)} violation(s)",
            code="FOREIGN_KEY_CHECK_FAILED",
        )


def _parse_synthetic_effect_record_id(record_id: str, prefix: str) -> tuple[str, str, str]:
    if not record_id.startswith(prefix):
        raise RecoveryVerificationError(
            f"invalid synthetic record_id {record_id!r}; expected prefix {prefix!r}",
            code="INVALID_SYNTHETIC_RECORD_ID",
        )
    body = record_id[len(prefix):]
    parts = body.split("|")
    if len(parts) != 3 or any(not part.strip() for part in parts):
        raise RecoveryVerificationError(
            f"invalid synthetic record_id {record_id!r}; expected {prefix}<asset_id>|<account>|<broker>",
            code="INVALID_SYNTHETIC_RECORD_ID",
        )
    return parts[0].strip(), parts[1].strip(), parts[2].strip()


def _scan_external_mmf_dir() -> dict[str, Any]:
    if not mmf_shared_configured():
        return {"configured": False, "dir": None, "files": {}}
    raw_dir = os.environ.get("FUTU_MMF_FUNDING_DIR", "").strip()
    mmf_dir = Path(raw_dir)
    if not mmf_dir.is_absolute() or not mmf_dir.is_dir():
        raise RecoveryVerificationError(
            f"configured FUTU_MMF_FUNDING_DIR is invalid or unreadable: {raw_dir!r}",
            code="MMF_SHARED_MISMATCH",
        )
    files: dict[str, dict[str, Any]] = {}
    for entry in sorted(mmf_dir.rglob("*")):
        if entry.is_file():
            rel = entry.relative_to(mmf_dir).as_posix()
            sha, size = _sha256_file(entry)
            files[rel] = {"sha256": sha, "size_bytes": size}
    return {"configured": True, "dir": str(mmf_dir), "files": files}


def _verify_recovery_bundle_contents(bundle_dir: Path) -> dict[str, Any]:
    """Independently verify all 3 SQLite DBs, effect chains, and evidence files read-only."""
    from src.app.cash_flow_effect_store import (
        verify_effect_source_digest,
        verify_effects_schema_readonly,
    )
    from src.app.operation_state._schema import verify_operation_state_schema_readonly

    portfolio_path = bundle_dir / "portfolio.sqlite3"
    effects_path = bundle_dir / "cash_flow_effects.sqlite3"
    operation_path = bundle_dir / "pm_operation_state.sqlite3"

    for required_path in (portfolio_path, effects_path, operation_path):
        if not required_path.is_file():
            raise RecoveryVerificationError(
                f"missing required recovery database: {required_path.name}",
                code="MISSING_RECOVERY_ARTIFACT",
            )

    # 1. Verify portfolio.sqlite3
    try:
        portfolio_info = verify_schema_readonly(portfolio_path)
    except Exception as exc:
        msg = str(exc)
        code = (
            "FOREIGN_KEY_CHECK_FAILED"
            if "foreign_key_check" in msg
            else "INTEGRITY_CHECK_FAILED"
        )
        raise RecoveryVerificationError(msg, code=code) from exc

    # 2. Verify pm_operation_state.sqlite3 via its schema owner and extract receipt valuation_refs
    op_conn = _open_readonly(operation_path)
    try:
        _verify_sqlite_pragmas(op_conn, "pm_operation_state.sqlite3")
        try:
            verify_operation_state_schema_readonly(op_conn, label="pm_operation_state.sqlite3")
        except Exception as exc:
            raise RecoveryVerificationError(
                str(exc),
                code="INTEGRITY_CHECK_FAILED",
            ) from exc
        receipt_valuation_refs = _extract_nav_receipt_valuation_refs(op_conn)
    except RecoveryVerificationError:
        raise
    except sqlite3.DatabaseError as exc:
        raise RecoveryVerificationError(
            f"pm_operation_state.sqlite3 verification failed: {exc}",
            code="INTEGRITY_CHECK_FAILED",
        ) from exc
    finally:
        op_conn.close()

    # 3. Verify cash_flow_effects.sqlite3 & cross-check against portfolio.sqlite3
    portfolio_conn: Optional[sqlite3.Connection] = None
    effects_conn: Optional[sqlite3.Connection] = None
    try:
        portfolio_conn = _open_readonly(portfolio_path)
        effects_conn = _open_readonly(effects_path)
        _verify_sqlite_pragmas(effects_conn, "cash_flow_effects.sqlite3")
        try:
            effects_meta = verify_effects_schema_readonly(
                effects_conn,
                label="cash_flow_effects.sqlite3",
            )
        except Exception as exc:
            raise RecoveryVerificationError(
                str(exc),
                code="INTEGRITY_CHECK_FAILED",
            ) from exc
        cutover_date = effects_meta["cutover_date"]
        effects_database_id = effects_meta["database_id"]

        applying_count = int(
            effects_conn.execute(
                "SELECT COUNT(*) FROM cash_flow_effects WHERE state = 'applying'"
            ).fetchone()[0]
        )
        if applying_count != 0:
            raise RecoveryVerificationError(
                f"cash_flow_effects has {applying_count} unresolved applying record(s)",
                code="APPLYING_EFFECT_PRESENT",
            )

        account_ids = {
            str(r["account_id"])
            for r in portfolio_conn.execute("SELECT account_id FROM accounts").fetchall()
        }
        cash_flow_ids = {
            str(r["record_id"])
            for r in portfolio_conn.execute("SELECT record_id FROM cash_flow").fetchall()
        }

        effect_rows = effects_conn.execute(
            """
            SELECT effect_id, effect_kind, hash_contract_version, record_id, version,
                   source_hash, source_json, state, account, broker, currency,
                   signed_amount, flow_date
            FROM cash_flow_effects
            ORDER BY effect_kind ASC, record_id ASC, version ASC
            """
        ).fetchall()

        chains: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for row in effect_rows:
            kind = str(row["effect_kind"] or "")
            if kind not in KNOWN_EFFECT_KINDS:
                raise RecoveryVerificationError(
                    f"unknown effect_kind in cash_flow_effects: {kind!r} (effect_id={row['effect_id']})",
                    code="UNKNOWN_EFFECT_KIND",
                )
            chains.setdefault((kind, str(row["record_id"])), []).append(row)

        kind_counts: dict[str, int] = {k: 0 for k in sorted(KNOWN_EFFECT_KINDS)}
        deleted_cash_flow_chains = 0

        for (kind, rec_id), chain in chains.items():
            kind_counts[kind] += 1
            versions = [int(item["version"]) for item in chain]
            expected_versions = list(range(1, len(chain) + 1))
            if versions != expected_versions:
                raise RecoveryVerificationError(
                    f"non-contiguous version chain for ({kind}, {rec_id}): {versions}",
                    code="EFFECT_VERSION_CHAIN_BROKEN",
                )
            decoded_chain: list[tuple[sqlite3.Row, dict[str, Any]]] = []
            for idx, item in enumerate(chain):
                try:
                    decoded_source = verify_effect_source_digest(
                        effect_id=str(item["effect_id"]),
                        hash_contract_version=str(item["hash_contract_version"] or ""),
                        source_hash=str(item["source_hash"] or ""),
                        source_json=str(item["source_json"]),
                        row_columns={
                            "record_id": item["record_id"],
                            "account": item["account"],
                            "broker": item["broker"],
                            "currency": item["currency"],
                            "signed_amount": item["signed_amount"],
                            "flow_date": item["flow_date"],
                        },
                    )
                except ValueError as exc:
                    raise RecoveryVerificationError(
                        str(exc),
                        code="EFFECT_VERSION_CHAIN_BROKEN",
                    ) from exc
                if decoded_source.get("deleted") is True:
                    if idx < 1:
                        raise RecoveryVerificationError(
                            f"deleted {kind} effect ({rec_id}) version {item['version']} has no predecessor version",
                            code="EFFECT_VERSION_CHAIN_BROKEN",
                        )
                    prev_verified_hash = str(chain[idx - 1]["source_hash"])
                    linked_prev_hash = decoded_source.get("previous_source_hash")
                    if linked_prev_hash != prev_verified_hash:
                        raise RecoveryVerificationError(
                            f"deleted {kind} effect ({rec_id}) version {item['version']} "
                            f"previous_source_hash mismatch: expected={prev_verified_hash}, "
                            f"actual={linked_prev_hash!r}",
                            code="EFFECT_VERSION_CHAIN_BROKEN",
                        )
                decoded_chain.append((item, decoded_source))

            latest, latest_source = decoded_chain[-1]

            if kind == "cash_flow":
                if latest_source.get("deleted") is True:
                    if rec_id in cash_flow_ids:
                        raise RecoveryVerificationError(
                            f"deleted cash_flow effect ({rec_id}) still exists in portfolio.sqlite3.cash_flow",
                            code="DELETED_EFFECT_STILL_IN_PRIMARY",
                        )
                    deleted_cash_flow_chains += 1
                else:
                    if rec_id not in cash_flow_ids:
                        raise RecoveryVerificationError(
                            f"active cash_flow effect ({rec_id}) is missing from portfolio.sqlite3.cash_flow",
                            code="ACTIVE_EFFECT_MISSING_FROM_PRIMARY",
                        )
            elif kind == "cash_holding_external_change":
                _asset_id, parsed_account, _broker = _parse_synthetic_effect_record_id(
                    rec_id,
                    "holding:",
                )
                if parsed_account != str(latest["account"]) or parsed_account not in account_ids:
                    raise RecoveryVerificationError(
                        f"cash_holding_external_change ({rec_id}) references missing/mismatched account: "
                        f"parsed={parsed_account!r}, row={latest['account']!r}",
                        code="ACCOUNT_MISSING_FOR_EFFECT",
                    )
            elif kind == "broker_cash_reconciliation":
                _asset_id, parsed_account, _broker = _parse_synthetic_effect_record_id(
                    rec_id,
                    "futu-reconciliation:",
                )
                if parsed_account != str(latest["account"]) or parsed_account not in account_ids:
                    raise RecoveryVerificationError(
                        f"broker_cash_reconciliation ({rec_id}) references missing/mismatched account: "
                        f"parsed={parsed_account!r}, row={latest['account']!r}",
                        code="ACCOUNT_MISSING_FOR_EFFECT",
                    )
                if rec_id in cash_flow_ids:
                    raise RecoveryVerificationError(
                        f"broker_cash_reconciliation ({rec_id}) collides with cash_flow.record_id",
                        code="INVALID_SYNTHETIC_RECORD_ID",
                    )

        # 4. Verify futu_sync_receipts/<acc>/latest.json against portfolio.sqlite3 holdings
        futu_receipts_checked: list[str] = []
        futu_dir = bundle_dir / "futu_sync_receipts"
        if futu_dir.is_dir():
            from datetime import UTC, datetime

            fetched_at = datetime.now(UTC)
            for latest_file in sorted(futu_dir.glob("*/latest.json")):
                acc = latest_file.parent.name
                try:
                    receipt = json.loads(latest_file.read_text(encoding="utf-8"))
                    if not isinstance(receipt, dict):
                        raise ValueError("latest.json must be a JSON object")
                except (json.JSONDecodeError, ValueError) as exc:
                    raise RecoveryVerificationError(
                        f"corrupt futu_sync_receipts/{acc}/latest.json: {exc}",
                        code="FUTU_RECEIPT_DIGEST_MISMATCH",
                    ) from exc
                receipt_account = receipt.get("account")
                if receipt_account is not None and str(receipt_account).strip() != acc:
                    raise RecoveryVerificationError(
                        f"futu_sync_receipts/{acc}/latest.json account mismatch: {receipt_account!r}",
                        code="FUTU_RECEIPT_DIGEST_MISMATCH",
                    )
                if receipt.get("success") is True:
                    expected_digest = receipt.get("holdings_digest")
                    if not _is_sha256_hex(expected_digest):
                        raise RecoveryVerificationError(
                            f"futu_sync_receipts/{acc}/latest.json has success=true "
                            "but lacks valid 64-char holdings_digest",
                            code="FUTU_RECEIPT_DIGEST_MISMATCH",
                        )
                    rows = portfolio_conn.execute(
                        "SELECT * FROM holdings WHERE account = ?",
                        (acc,),
                    ).fetchall()
                    holdings = _convert_raw_holdings(
                        [_row_to_raw_holding_record(r, fetched_at=fetched_at) for r in rows]
                    )
                    if not futu_holdings_digest_matches(receipt, holdings):
                        raise RecoveryVerificationError(
                            f"futu_sync_receipts/{acc}/latest.json holdings_digest mismatch: "
                            f"receipt={expected_digest}",
                            code="FUTU_RECEIPT_DIGEST_MISMATCH",
                        )
                futu_receipts_checked.append(acc)

        # 5. Verify nav_valuation_evidence files AND reverse-lookup every NAV valuation_ref
        nav_evidence_count = 0
        nav_ev_dir = bundle_dir / "nav_valuation_evidence"
        if nav_ev_dir.is_dir():
            for ev_file in sorted(nav_ev_dir.rglob("*.json")):
                rel_parts = ev_file.relative_to(nav_ev_dir).parts
                if len(rel_parts) != 3:
                    raise RecoveryVerificationError(
                        f"unexpected nav_valuation_evidence layout: {ev_file}",
                        code="INTEGRITY_CHECK_FAILED",
                    )
                ev_account, ev_date, ev_name = rel_parts
                ev_digest = ev_name[:-5]
                try:
                    artifact = json.loads(ev_file.read_text(encoding="utf-8"))
                    NavValuationEvidenceStore._validate_artifact(
                        artifact,
                        expected_account=ev_account,
                        expected_nav_date=ev_date,
                        expected_digest=ev_digest,
                    )
                except Exception as exc:
                    raise RecoveryVerificationError(
                        f"corrupt nav_valuation_evidence {ev_file.relative_to(bundle_dir)}: {exc}",
                        code="INTEGRITY_CHECK_FAILED",
                    ) from exc
                nav_evidence_count += 1

        ev_store = NavValuationEvidenceStore(root=nav_ev_dir)
        nav_evidence_referenced_count = 0
        nav_rows = portfolio_conn.execute(
            "SELECT record_id, account, date, details_json FROM nav_history "
            "WHERE details_json IS NOT NULL ORDER BY account ASC, date ASC"
        ).fetchall()
        for nav_row in nav_rows:
            raw_details = str(nav_row["details_json"] or "").strip()
            if not raw_details:
                continue
            try:
                details_obj = json.loads(raw_details)
            except json.JSONDecodeError as exc:
                raise RecoveryVerificationError(
                    f"corrupt nav_history.details_json for {nav_row['record_id']}: {exc}",
                    code="INTEGRITY_CHECK_FAILED",
                ) from exc
            if not isinstance(details_obj, dict):
                continue
            finality = details_obj.get("finality")
            if not isinstance(finality, Mapping):
                continue
            provenance = finality.get("provenance")
            if not isinstance(provenance, Mapping):
                continue
            valuation_ref = provenance.get("valuation_ref")
            if valuation_ref in (None, ""):
                continue
            try:
                ev_store.load(
                    str(valuation_ref),
                    expected_account=str(nav_row["account"]),
                    expected_nav_date=str(nav_row["date"]),
                )
            except FileNotFoundError as exc:
                raise RecoveryVerificationError(
                    f"missing referenced NAV valuation evidence for "
                    f"{nav_row['account']} {nav_row['date']}: {valuation_ref}",
                    code="MISSING_RECOVERY_ARTIFACT",
                ) from exc
            except Exception as exc:
                raise RecoveryVerificationError(
                    f"invalid referenced NAV valuation evidence for "
                    f"{nav_row['account']} {nav_row['date']}: {exc}",
                    code="INTEGRITY_CHECK_FAILED",
                ) from exc
            nav_evidence_referenced_count += 1

        nav_receipt_evidence_referenced_count = 0
        for receipt_key, exp_account, exp_date, val_ref, exp_ev_digest in receipt_valuation_refs:
            if not exp_account or not exp_date:
                raise RecoveryVerificationError(
                    f"nav_receipt_outbox {receipt_key} valuation_ref lacks account/date scope: "
                    f"account={exp_account!r}, date={exp_date!r}",
                    code="INTEGRITY_CHECK_FAILED",
                )
            try:
                loaded_ev = ev_store.load(
                    val_ref,
                    expected_account=exp_account,
                    expected_nav_date=exp_date,
                )
            except FileNotFoundError as exc:
                raise RecoveryVerificationError(
                    f"missing referenced NAV receipt valuation evidence for "
                    f"{receipt_key} ({exp_account} {exp_date}): {val_ref}",
                    code="MISSING_RECOVERY_ARTIFACT",
                ) from exc
            except Exception as exc:
                raise RecoveryVerificationError(
                    f"invalid referenced NAV receipt valuation evidence for "
                    f"{receipt_key} ({exp_account} {exp_date}): {exc}",
                    code="INTEGRITY_CHECK_FAILED",
                ) from exc
            if exp_ev_digest is not None and loaded_ev.get("artifact_digest") != exp_ev_digest:
                raise RecoveryVerificationError(
                    f"NAV receipt valuation evidence digest mismatch for {receipt_key}: "
                    f"expected={exp_ev_digest}, actual={loaded_ev.get('artifact_digest')}",
                    code="INTEGRITY_CHECK_FAILED",
                )
            nav_evidence_referenced_count += 1
            nav_receipt_evidence_referenced_count += 1

        # 6. Verify compensation_tasks.jsonl syntax if present
        comp_file = bundle_dir / "compensation_tasks.jsonl"
        comp_lines = 0
        if comp_file.is_file():
            for idx, line in enumerate(comp_file.read_text(encoding="utf-8").splitlines(), start=1):
                if not line.strip():
                    continue
                try:
                    parsed = json.loads(line)
                    if not isinstance(parsed, dict):
                        raise ValueError("line must be a JSON object")
                except (json.JSONDecodeError, ValueError) as exc:
                    raise RecoveryVerificationError(
                        f"corrupt compensation_tasks.jsonl line {idx}: {exc}",
                        code="INTEGRITY_CHECK_FAILED",
                    ) from exc
                comp_lines += 1

        return {
            "portfolio": portfolio_info,
            "effects_cutover_date": cutover_date,
            "effects_database_id": effects_database_id,
            "applying_count": applying_count,
            "effect_chain_counts": kind_counts,
            "deleted_cash_flow_chains": deleted_cash_flow_chains,
            "futu_receipts_checked": futu_receipts_checked,
            "nav_valuation_evidence_count": nav_evidence_count,
            "nav_valuation_evidence_referenced_count": nav_evidence_referenced_count,
            "nav_receipt_valuation_evidence_referenced_count": nav_receipt_evidence_referenced_count,
            "compensation_jsonl_lines": comp_lines,
        }
    except RecoveryVerificationError:
        raise
    except sqlite3.DatabaseError as exc:
        raise RecoveryVerificationError(
            f"SQLite recovery verification failed: {exc}",
            code="INTEGRITY_CHECK_FAILED",
        ) from exc
    finally:
        if effects_conn is not None:
            effects_conn.close()
        if portfolio_conn is not None:
            portfolio_conn.close()


def export_readonly(
    *,
    out_path: Path | str,
    db_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Export a standalone read-only copy of portfolio.sqlite3 with SHA-256 sidecar."""
    source_path = (
        Path(db_path).expanduser().resolve()
        if db_path is not None
        else config.get_sqlite_db_path().resolve()
    )
    target = Path(out_path).expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    if target.exists():
        raise FileExistsError(f"export output already exists: {target}")
    sha_path = Path(f"{target}.sha256")
    if sha_path.exists():
        raise FileExistsError(f"export sha256 sidecar already exists: {sha_path}")

    _sqlite_backup_file(source_path, target)
    verification = verify_schema_readonly(target)
    sha256_hex, size_bytes = _sha256_file(target)
    sha_content = f"{sha256_hex}  {target.name}\n"
    fd = os.open(sha_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(sha_content)
        handle.flush()
        os.fsync(handle.fileno())
    return {
        "success": True,
        "mode": "export-readonly",
        "source": str(source_path),
        "output": str(target),
        "sha256": sha256_hex,
        "size_bytes": size_bytes,
        "sha256_file": str(sha_path),
        "integrity_check": verification["integrity_check"],
        "foreign_key_check": verification["foreign_key_check"],
        "schema_version": verification["schema_version"],
        "write_seq": verification["write_seq"],
    }


ONLINE_QUIESCE_MAX_TTL_SECONDS = float(BackupQuiesceCoordinator.MAX_TTL_SECONDS)
ONLINE_QUIESCE_MIN_TTL_SECONDS = 15.0
ONLINE_QUIESCE_COPY_HEADROOM_SECONDS = 30.0
ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS = (
    ONLINE_QUIESCE_MAX_TTL_SECONDS - ONLINE_QUIESCE_COPY_HEADROOM_SECONDS
)


def _validate_online_quiesce_lease(
    lease: Any,
    *,
    requested_ttl: float,
) -> tuple[str, float, dict[str, Any]]:
    """Fail closed unless acquire returned an active quiesce lease with a non-empty lease_id."""
    if not isinstance(lease, Mapping):
        raise BackupQuiesceError(
            "online quiesce acquire returned non-object lease payload",
            code="ONLINE_QUIESCE_UNAVAILABLE",
        )
    if lease.get("success") is not True or lease.get("quiescing") is not True:
        raise BackupQuiesceError(
            "online quiesce acquire did not establish an active quiesce lease",
            code="ONLINE_QUIESCE_UNAVAILABLE",
        )
    raw_lease_id = lease.get("lease_id")
    if not isinstance(raw_lease_id, str) or not raw_lease_id.strip():
        raise BackupQuiesceError(
            "online quiesce acquire returned missing or empty lease_id",
            code="ONLINE_QUIESCE_UNAVAILABLE",
        )
    lease_id = raw_lease_id.strip()
    effective_ttl = float(requested_ttl)
    raw_ttl = lease.get("ttl_seconds")
    if raw_ttl is not None:
        if isinstance(raw_ttl, bool):
            raise BackupQuiesceError(
                "online quiesce acquire returned invalid ttl_seconds",
                code="ONLINE_QUIESCE_UNAVAILABLE",
            )
        try:
            granted_ttl = float(raw_ttl)
        except (TypeError, ValueError) as exc:
            raise BackupQuiesceError(
                f"online quiesce acquire returned non-numeric ttl_seconds: {raw_ttl!r}",
                code="ONLINE_QUIESCE_UNAVAILABLE",
            ) from exc
        if not math.isfinite(granted_ttl) or granted_ttl <= 0:
            raise BackupQuiesceError(
                f"online quiesce acquire returned invalid ttl_seconds: {raw_ttl!r}",
                code="ONLINE_QUIESCE_UNAVAILABLE",
            )
        effective_ttl = min(effective_ttl, granted_ttl)
    return lease_id, effective_ttl, dict(lease)


def _validate_online_quiesce_status(
    status_payload: Any,
    *,
    expected_lease_id: str,
) -> Optional[float]:
    if not isinstance(status_payload, Mapping):
        raise BackupQuiesceError(
            "online quiesce status probe returned non-object payload",
            code="ONLINE_QUIESCE_EXPIRED",
        )
    if status_payload.get("success") is not True or status_payload.get("quiescing") is not True:
        raise BackupQuiesceError(
            f"online quiesce lease {expected_lease_id} is no longer active",
            code="ONLINE_QUIESCE_EXPIRED",
        )
    active_id = status_payload.get("lease_id")
    if not isinstance(active_id, str) or active_id.strip() != expected_lease_id:
        raise BackupQuiesceError(
            f"online quiesce lease mismatch: expected {expected_lease_id!r}, got {active_id!r}",
            code="ONLINE_QUIESCE_EXPIRED",
        )
    raw_remaining = status_payload.get("remaining_seconds")
    if raw_remaining is None:
        return None
    if isinstance(raw_remaining, bool):
        raise BackupQuiesceError(
            f"online quiesce status probe returned invalid remaining_seconds: {raw_remaining!r}",
            code="ONLINE_QUIESCE_EXPIRED",
        )
    try:
        remaining_seconds = float(raw_remaining)
    except (TypeError, ValueError) as exc:
        raise BackupQuiesceError(
            f"online quiesce status probe returned non-numeric remaining_seconds: {raw_remaining!r}",
            code="ONLINE_QUIESCE_EXPIRED",
        ) from exc
    if not math.isfinite(remaining_seconds) or remaining_seconds <= 0:
        raise BackupQuiesceError(
            f"online quiesce lease {expected_lease_id} has no remaining TTL ({raw_remaining!r})",
            code="ONLINE_QUIESCE_EXPIRED",
        )
    return remaining_seconds


class _OnlineQuiesceLease(dict):
    """Dict-compatible active online quiesce lease handle with deadline and status assertions."""

    def __init__(
        self,
        lease_data: Mapping[str, Any],
        *,
        lease_id: str,
        deadline_mono: float,
        status_probe: Optional[Callable[[], Any]] = None,
    ) -> None:
        super().__init__(lease_data)
        self.lease_id = lease_id
        self.deadline_mono = float(deadline_mono)
        self._status_probe = status_probe

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_mono - time.monotonic())

    def effective_lock_timeout(self, requested_timeout: float) -> float:
        return min(float(requested_timeout), self.remaining_seconds())

    def assert_active(self) -> None:
        probe_started_mono = time.monotonic()
        if probe_started_mono >= self.deadline_mono:
            raise BackupQuiesceError(
                f"online quiesce lease {self.lease_id} expired before backup completed",
                code="ONLINE_QUIESCE_EXPIRED",
            )
        if self._status_probe is not None:
            try:
                status_payload = self._status_probe()
            except BackupQuiesceError:
                raise
            except Exception as exc:
                raise BackupQuiesceError(
                    f"failed to verify active online quiesce lease {self.lease_id}: {exc}",
                    code="ONLINE_QUIESCE_EXPIRED",
                ) from exc
            reported_remaining = _validate_online_quiesce_status(
                status_payload,
                expected_lease_id=self.lease_id,
            )
            if reported_remaining is not None:
                self.deadline_mono = min(
                    self.deadline_mono,
                    probe_started_mono + reported_remaining,
                )
            if time.monotonic() >= self.deadline_mono:
                raise BackupQuiesceError(
                    f"online quiesce lease {self.lease_id} expired before backup completed",
                    code="ONLINE_QUIESCE_EXPIRED",
                )


@contextmanager
def _online_api_quiesce_barrier(
    *,
    service_url: Optional[str],
    quiesce_client: Optional[Any],
    timeout: float,
) -> Iterator[_OnlineQuiesceLease]:
    """Notify the running local API to quiesce writes/claims before taking LOCK_EX."""
    validated_timeout = validate_quiesce_timeout(timeout)
    assert validated_timeout is not None
    if validated_timeout > ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS:
        raise BackupQuiesceError(
            f"online quiesce timeout ({validated_timeout:.2f}s) exceeds maximum supported online "
            f"quiesce window ({ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS:.0f}s; max lease TTL is "
            f"{ONLINE_QUIESCE_MAX_TTL_SECONDS:.0f}s with {ONLINE_QUIESCE_COPY_HEADROOM_SECONDS:.0f}s "
            "copy headroom)",
            code="ONLINE_QUIESCE_TIMEOUT_EXCEEDED",
        )
    ttl_seconds = min(
        ONLINE_QUIESCE_MAX_TTL_SECONDS,
        max(
            ONLINE_QUIESCE_MIN_TTL_SECONDS,
            float(validated_timeout) + ONLINE_QUIESCE_COPY_HEADROOM_SECONDS,
        ),
    )
    reason = "consistent-recovery-backup"

    if quiesce_client is not None:
        if hasattr(quiesce_client, "acquire") and callable(quiesce_client.acquire):
            acquired_mono = time.monotonic()
            try:
                raw_lease = quiesce_client.acquire(ttl_seconds=ttl_seconds, reason=reason)
            except RuntimeError as exc:
                raise BackupQuiesceError(str(exc), code="ONLINE_QUIESCE_CONFLICT") from exc
            except Exception as exc:
                raise BackupQuiesceError(
                    f"failed to acquire online quiesce barrier: {exc}",
                    code="ONLINE_QUIESCE_UNAVAILABLE",
                ) from exc
            lease_id, effective_ttl, lease_dict = _validate_online_quiesce_lease(
                raw_lease,
                requested_ttl=ttl_seconds,
            )
            status_probe = (
                quiesce_client.status
                if hasattr(quiesce_client, "status") and callable(quiesce_client.status)
                else None
            )
            lease_handle = _OnlineQuiesceLease(
                lease_dict,
                lease_id=lease_id,
                deadline_mono=acquired_mono + effective_ttl,
                status_probe=status_probe,
            )
            try:
                yield lease_handle
            finally:
                try:
                    quiesce_client.release(lease_id=lease_id)
                except Exception:
                    pass
            return

        if hasattr(quiesce_client, "post") and callable(quiesce_client.post):
            acquired_mono = time.monotonic()
            resp = quiesce_client.post(
                "/internal/backup-quiesce/acquire",
                json={"ttl_seconds": ttl_seconds, "reason": reason},
            )
            if resp.status_code == 409:
                raise BackupQuiesceError(
                    "online quiesce barrier is already active",
                    code="ONLINE_QUIESCE_CONFLICT",
                )
            if resp.status_code != 200:
                raise BackupQuiesceError(
                    f"online quiesce acquire returned HTTP {resp.status_code}",
                    code="ONLINE_QUIESCE_UNAVAILABLE",
                )
            try:
                raw_lease = resp.json()
            except Exception as exc:
                raise BackupQuiesceError(
                    f"online quiesce acquire returned invalid JSON: {exc}",
                    code="ONLINE_QUIESCE_UNAVAILABLE",
                ) from exc
            lease_id, effective_ttl, lease_dict = _validate_online_quiesce_lease(
                raw_lease,
                requested_ttl=ttl_seconds,
            )

            def _probe_http_client() -> Any:
                status_resp = quiesce_client.get("/internal/backup-quiesce/status")
                if status_resp.status_code != 200:
                    raise BackupQuiesceError(
                        f"online quiesce status returned HTTP {status_resp.status_code}",
                        code="ONLINE_QUIESCE_EXPIRED",
                    )
                return status_resp.json()

            status_probe = (
                _probe_http_client
                if hasattr(quiesce_client, "get") and callable(quiesce_client.get)
                else None
            )
            lease_handle = _OnlineQuiesceLease(
                lease_dict,
                lease_id=lease_id,
                deadline_mono=acquired_mono + effective_ttl,
                status_probe=status_probe,
            )
            try:
                yield lease_handle
            finally:
                try:
                    quiesce_client.post(
                        "/internal/backup-quiesce/release",
                        json={"lease_id": lease_id},
                    )
                except Exception:
                    pass
            return

        raise BackupQuiesceError(
            "invalid quiesce_client: expected acquire/release methods or HTTP post client",
            code="ONLINE_QUIESCE_UNAVAILABLE",
        )

    resolved_url = str(service_url or config.get_service_url()).rstrip("/")
    parsed = urllib_parse.urlparse(resolved_url)
    if parsed.scheme not in {"http", "https"} or not is_loopback_host(parsed.hostname or ""):
        raise BackupQuiesceError(
            f"online quiesce endpoint must target a loopback service URL, got {resolved_url!r}",
            code="ONLINE_QUIESCE_UNAVAILABLE",
        )

    http_timeout = min(5.0, max(1.0, float(validated_timeout) if validated_timeout > 0 else 5.0))
    acquire_body = json.dumps({"ttl_seconds": ttl_seconds, "reason": reason}).encode("utf-8")
    acquire_req = urllib_request.Request(
        f"{resolved_url}/internal/backup-quiesce/acquire",
        data=acquire_body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    acquired_mono = time.monotonic()
    try:
        with urllib_request.urlopen(acquire_req, timeout=http_timeout) as response:
            if response.status != 200:
                raise BackupQuiesceError(
                    f"online quiesce acquire failed with HTTP {response.status}",
                    code="ONLINE_QUIESCE_UNAVAILABLE",
                )
            raw_lease = json.loads(response.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        if exc.code == 409:
            raise BackupQuiesceError(
                "online quiesce barrier is already active on API service",
                code="ONLINE_QUIESCE_CONFLICT",
            ) from exc
        raise BackupQuiesceError(
            f"online quiesce acquire rejected with HTTP {exc.code}",
            code="ONLINE_QUIESCE_UNAVAILABLE",
        ) from exc
    except BackupQuiesceError:
        raise
    except Exception as exc:
        raise BackupQuiesceError(
            f"failed to reach loopback online quiesce endpoint {resolved_url}: {exc}",
            code="ONLINE_QUIESCE_UNAVAILABLE",
        ) from exc

    lease_id, effective_ttl, lease_dict = _validate_online_quiesce_lease(
        raw_lease,
        requested_ttl=ttl_seconds,
    )

    def _probe_urllib_status() -> Any:
        status_req = urllib_request.Request(
            f"{resolved_url}/internal/backup-quiesce/status",
            method="GET",
        )
        with urllib_request.urlopen(status_req, timeout=http_timeout) as response:
            if response.status != 200:
                raise BackupQuiesceError(
                    f"online quiesce status failed with HTTP {response.status}",
                    code="ONLINE_QUIESCE_EXPIRED",
                )
            return json.loads(response.read().decode("utf-8"))

    lease_handle = _OnlineQuiesceLease(
        lease_dict,
        lease_id=lease_id,
        deadline_mono=acquired_mono + effective_ttl,
        status_probe=_probe_urllib_status,
    )
    try:
        yield lease_handle
    finally:
        release_body = json.dumps({"lease_id": lease_id}).encode("utf-8")
        release_req = urllib_request.Request(
            f"{resolved_url}/internal/backup-quiesce/release",
            data=release_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib_request.urlopen(release_req, timeout=http_timeout):
                pass
        except Exception:
            pass


def backup_consistent_recovery(
    *,
    out_dir: Path | str,
    data_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    effects_db_path: Optional[Path | str] = None,
    operation_db_path: Optional[Path | str] = None,
    quiesce_mode: str = "maintenance",
    timeout: float = 30.0,
    service_url: Optional[str] = None,
    quiesce_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """Capture a host-quiesced consistent recovery set (3 DBs + evidence + manifest)."""
    normalized_mode = str(quiesce_mode or "").strip().lower()
    if normalized_mode not in {"maintenance", "online"}:
        raise ValueError(
            f"unsupported quiesce_mode: {quiesce_mode!r}; expected 'maintenance' or 'online'"
        )
    if timeout is None:
        raise ValueError("timeout must be a finite non-negative number, got None")
    validated_timeout = validate_quiesce_timeout(timeout)
    assert validated_timeout is not None

    if normalized_mode == "online":
        if (
            quiesce_client is None
            and service_url is None
            and not config.get_backup_online_quiesce_enabled()
        ):
            raise BackupQuiesceError(
                "online quiesce barrier is not enabled (set service.backup_quiesce.enabled=true or pass service_url)",
                code="ONLINE_QUIESCE_NOT_ENABLED",
            )
        if validated_timeout > ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS:
            raise BackupQuiesceError(
                f"online quiesce timeout ({validated_timeout:.2f}s) exceeds maximum supported online "
                f"quiesce window ({ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS:.0f}s; max lease TTL is "
                f"{ONLINE_QUIESCE_MAX_TTL_SECONDS:.0f}s with {ONLINE_QUIESCE_COPY_HEADROOM_SECONDS:.0f}s "
                "copy headroom)",
                code="ONLINE_QUIESCE_TIMEOUT_EXCEEDED",
            )

    resolved_data_dir = (
        Path(data_dir).expanduser().resolve()
        if data_dir is not None
        else config.get_data_dir().resolve()
    )
    target_dir = Path(out_dir).expanduser()
    if not target_dir.is_absolute():
        target_dir = Path.cwd() / target_dir
    if target_dir.exists():
        if not target_dir.is_dir() or any(target_dir.iterdir()):
            raise RecoveryVerificationError(
                f"backup output directory already exists and is not empty: {target_dir}",
                code="TARGET_DIR_NOT_EMPTY",
            )

    portfolio_src = (
        Path(db_path).expanduser().resolve()
        if db_path is not None
        else (
            resolved_data_dir / "portfolio.sqlite3"
            if data_dir is not None
            else config.get_sqlite_db_path().resolve()
        )
    )
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    from src.app.operation_state_store import OperationStateStore

    effects_src = (
        Path(effects_db_path).expanduser().resolve()
        if effects_db_path is not None
        else (
            resolved_data_dir / "cash_flow_effects.sqlite3"
            if data_dir is not None
            else CashFlowEffectStore.resolve_db_path().resolve()
        )
    )
    operation_src = (
        Path(operation_db_path).expanduser().resolve()
        if operation_db_path is not None
        else (
            resolved_data_dir / "pm_operation_state.sqlite3"
            if data_dir is not None
            else OperationStateStore.resolve_db_path().resolve()
        )
    )

    api_quiesce_ctx = (
        _online_api_quiesce_barrier(
            service_url=service_url,
            quiesce_client=quiesce_client,
            timeout=validated_timeout,
        )
        if normalized_mode == "online"
        else nullcontext()
    )

    with api_quiesce_ctx as online_lease:
        if isinstance(online_lease, _OnlineQuiesceLease):
            online_lease.assert_active()
            lock_timeout = online_lease.effective_lock_timeout(validated_timeout)
        else:
            lock_timeout = validated_timeout
        with host_quiesce_exclusive(data_dir=resolved_data_dir, timeout=lock_timeout):
            def _assert_online_lease() -> None:
                if isinstance(online_lease, _OnlineQuiesceLease):
                    online_lease.assert_active()

            _assert_online_lease()
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            stage_dir = Path(
                tempfile.mkdtemp(prefix=f".{target_dir.name}.staging-", dir=str(target_dir.parent))
            )
            try:
                for src_db, dst_name in (
                    (portfolio_src, "portfolio.sqlite3"),
                    (effects_src, "cash_flow_effects.sqlite3"),
                    (operation_src, "pm_operation_state.sqlite3"),
                ):
                    _assert_online_lease()
                    _sqlite_backup_file(src_db, stage_dir / dst_name)

                # Copy local evidence artifacts present in data_dir.
                _assert_online_lease()
                for subdir_name in ("futu_sync_receipts", "nav_valuation_evidence"):
                    src_sub = resolved_data_dir / subdir_name
                    if src_sub.is_dir():
                        _assert_online_lease()
                        shutil.copytree(src_sub, stage_dir / subdir_name)
                comp_src = resolved_data_dir / "compensation_tasks.jsonl"
                if comp_src.is_file():
                    _assert_online_lease()
                    shutil.copy2(comp_src, stage_dir / "compensation_tasks.jsonl")

                _assert_online_lease()
                external_mmf = _scan_external_mmf_dir()
                _assert_online_lease()
                verification = _verify_recovery_bundle_contents(stage_dir)

                _assert_online_lease()
                files_manifest: dict[str, dict[str, Any]] = {}
                for file_path in sorted(stage_dir.rglob("*")):
                    if not file_path.is_file():
                        continue
                    rel = file_path.relative_to(stage_dir).as_posix()
                    sha, size = _sha256_file(file_path)
                    files_manifest[rel] = {
                        "sha256": sha,
                        "size_bytes": size,
                        "required": rel in REQUIRED_RECOVERY_DBS,
                    }

                manifest = {
                    "manifest_version": MANIFEST_VERSION,
                    "mode": "consistent-recovery",
                    "quiesce_mode": normalized_mode,
                    "created_at_utc": utc_now_iso(),
                    "portfolio_schema_version": verification["portfolio"]["schema_version"],
                    "portfolio_write_seq": verification["portfolio"]["write_seq"],
                    "portfolio_database_id": verification["portfolio"]["database_id"],
                    "effects_cutover_date": verification["effects_cutover_date"],
                    "effects_database_id": verification["effects_database_id"],
                    "files": files_manifest,
                    "external_mmf_funding": external_mmf,
                    "verification": verification,
                }
                manifest_bytes = json.dumps(
                    manifest,
                    ensure_ascii=False,
                    sort_keys=True,
                    indent=2,
                ).encode("utf-8") + b"\n"
                manifest_path = stage_dir / "manifest.json"
                with manifest_path.open("wb") as handle:
                    handle.write(manifest_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

                _assert_online_lease()

                if target_dir.exists():
                    target_dir.rmdir()
                stage_dir.rename(target_dir)
            except Exception:
                shutil.rmtree(stage_dir, ignore_errors=True)
                raise

    return {
        "success": True,
        "mode": "consistent-recovery",
        "quiesce_mode": normalized_mode,
        "out_dir": str(target_dir),
        "manifest_path": str(target_dir / "manifest.json"),
        "manifest_sha256": manifest_sha,
        "file_count": len(files_manifest),
        "portfolio_write_seq": verification["portfolio"]["write_seq"],
        "verification": verification,
    }


def _validate_manifest_and_files(
    bundle_dir: Path,
    *,
    expected_manifest_sha256: Optional[str] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    manifest_path = bundle_dir / "manifest.json"
    if not manifest_path.is_file():
        raise RecoveryVerificationError(
            f"recovery set is missing manifest.json: {bundle_dir}",
            code="MISSING_RECOVERY_ARTIFACT",
        )
    raw_manifest_bytes = manifest_path.read_bytes()
    actual_manifest_sha = hashlib.sha256(raw_manifest_bytes).hexdigest()
    if expected_manifest_sha256 is not None:
        expected_clean = str(expected_manifest_sha256).strip().lower()
        if not _is_sha256_hex(expected_clean) or actual_manifest_sha != expected_clean:
            raise RecoveryVerificationError(
                f"manifest.json sha256 mismatch: expected={expected_manifest_sha256!r}, "
                f"actual={actual_manifest_sha}",
                code="MANIFEST_TAMPERED",
            )
    try:
        manifest = json.loads(raw_manifest_bytes.decode("utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("manifest must be a JSON object")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise RecoveryVerificationError(
            f"corrupt manifest.json: {exc}",
            code="MANIFEST_TAMPERED",
        ) from exc

    if manifest.get("manifest_version") != MANIFEST_VERSION:
        raise RecoveryVerificationError(
            f"unsupported manifest_version: {manifest.get('manifest_version')!r}",
            code="MANIFEST_TAMPERED",
        )
    if manifest.get("mode") != "consistent-recovery":
        raise RecoveryVerificationError(
            f"invalid manifest mode: {manifest.get('mode')!r}",
            code="MANIFEST_TAMPERED",
        )
    if manifest.get("quiesce_mode") not in {"maintenance", "online"}:
        raise RecoveryVerificationError(
            f"invalid manifest quiesce_mode: {manifest.get('quiesce_mode')!r}",
            code="MANIFEST_TAMPERED",
        )
    if not isinstance(manifest.get("created_at_utc"), str) or not manifest["created_at_utc"].strip():
        raise RecoveryVerificationError(
            "manifest.json missing created_at_utc",
            code="MANIFEST_TAMPERED",
        )
    for int_field in ("portfolio_schema_version", "portfolio_write_seq"):
        raw_int = manifest.get(int_field)
        if type(raw_int) is not int or raw_int < 0:
            raise RecoveryVerificationError(
                f"manifest.json invalid {int_field}: {raw_int!r}",
                code="MANIFEST_TAMPERED",
            )
    for str_field in ("portfolio_database_id", "effects_cutover_date", "effects_database_id"):
        raw_str = manifest.get(str_field)
        if not isinstance(raw_str, str) or not raw_str.strip():
            raise RecoveryVerificationError(
                f"manifest.json missing or invalid {str_field}",
                code="MANIFEST_TAMPERED",
            )
    files_spec = manifest.get("files")
    if not isinstance(files_spec, Mapping):
        raise RecoveryVerificationError(
            "manifest.json files section is invalid",
            code="MANIFEST_TAMPERED",
        )
    for req_db in REQUIRED_RECOVERY_DBS:
        if req_db not in files_spec:
            raise RecoveryVerificationError(
                f"manifest.json omits required database: {req_db}",
                code="MISSING_RECOVERY_ARTIFACT",
            )

    # Strictly validate external_mmf_funding section (cannot be deleted to bypass check).
    if "external_mmf_funding" not in manifest or not isinstance(
        manifest["external_mmf_funding"], Mapping
    ):
        raise RecoveryVerificationError(
            "manifest.json missing or invalid external_mmf_funding section",
            code="MANIFEST_TAMPERED",
        )
    manifest_mmf = manifest["external_mmf_funding"]
    if (
        "configured" not in manifest_mmf
        or type(manifest_mmf["configured"]) is not bool
        or "files" not in manifest_mmf
        or not isinstance(manifest_mmf["files"], Mapping)
        or "dir" not in manifest_mmf
    ):
        raise RecoveryVerificationError(
            "manifest.json external_mmf_funding section has invalid structure",
            code="MANIFEST_TAMPERED",
        )
    manifest_mmf_configured = manifest_mmf["configured"]
    if not manifest_mmf_configured:
        if manifest_mmf["dir"] is not None or manifest_mmf["files"]:
            raise RecoveryVerificationError(
                "manifest.json external_mmf_funding inconsistent when configured=false",
                code="MANIFEST_TAMPERED",
            )
    else:
        if not isinstance(manifest_mmf["dir"], str) or not manifest_mmf["dir"].strip():
            raise RecoveryVerificationError(
                "manifest.json external_mmf_funding missing dir when configured=true",
                code="MANIFEST_TAMPERED",
            )
        for rel_mmf, mmf_entry in manifest_mmf["files"].items():
            if (
                not isinstance(rel_mmf, str)
                or not rel_mmf
                or not isinstance(mmf_entry, Mapping)
                or not _is_sha256_hex(mmf_entry.get("sha256"))
                or type(mmf_entry.get("size_bytes")) is not int
                or mmf_entry["size_bytes"] < 0
            ):
                raise RecoveryVerificationError(
                    f"manifest.json external_mmf_funding invalid entry: {rel_mmf!r}",
                    code="MANIFEST_TAMPERED",
                )

    resolved_bundle = bundle_dir.resolve()
    declared_paths: set[str] = set()
    for rel_path, entry in files_spec.items():
        if not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/") or ".." in Path(rel_path).parts:
            raise RecoveryVerificationError(
                f"illegal relative path in manifest: {rel_path!r}",
                code="MANIFEST_TAMPERED",
            )
        if (
            not isinstance(entry, Mapping)
            or not _is_sha256_hex(entry.get("sha256"))
            or type(entry.get("size_bytes")) is not int
            or entry["size_bytes"] < 0
        ):
            raise RecoveryVerificationError(
                f"invalid manifest entry for {rel_path}",
                code="MANIFEST_TAMPERED",
            )
        candidate = (resolved_bundle / rel_path).resolve()
        try:
            candidate.relative_to(resolved_bundle)
        except ValueError as exc:
            raise RecoveryVerificationError(
                f"manifest path escapes bundle root: {rel_path}",
                code="MANIFEST_TAMPERED",
            ) from exc
        if not candidate.is_file():
            raise RecoveryVerificationError(
                f"recovery artifact missing: {rel_path}",
                code="MISSING_RECOVERY_ARTIFACT",
            )
        actual_sha, actual_size = _sha256_file(candidate)
        if actual_sha != entry["sha256"] or actual_size != entry["size_bytes"]:
            raise RecoveryVerificationError(
                f"recovery artifact tampered: {rel_path} "
                f"(expected sha256={entry['sha256']}, actual={actual_sha})",
                code="MANIFEST_TAMPERED",
            )
        declared_paths.add(rel_path)

    # Detect unexpected extra files in bundle_dir (except manifest.json itself).
    actual_paths = {
        p.relative_to(resolved_bundle).as_posix()
        for p in resolved_bundle.rglob("*")
        if p.is_file() and p.relative_to(resolved_bundle).as_posix() != "manifest.json"
    }
    extra_paths = sorted(actual_paths - declared_paths)
    if extra_paths:
        raise RecoveryVerificationError(
            f"unexpected undeclared file(s) in recovery set: {extra_paths}",
            code="MANIFEST_TAMPERED",
        )

    # Verify external MMF shared directory if configured either in manifest or environment.
    if manifest_mmf_configured or mmf_shared_configured():
        live_mmf = _scan_external_mmf_dir()
        if not live_mmf["configured"]:
            raise RecoveryVerificationError(
                "recovery set requires FUTU_MMF_FUNDING_DIR but it is not configured",
                code="MMF_SHARED_MISMATCH",
            )
        if not manifest_mmf_configured:
            raise RecoveryVerificationError(
                "FUTU_MMF_FUNDING_DIR is configured in target environment but manifest declares configured=false",
                code="MMF_SHARED_MISMATCH",
            )
        expected_mmf_files = manifest_mmf["files"]
        if live_mmf["files"] != expected_mmf_files:
            raise RecoveryVerificationError(
                "external FUTU_MMF_FUNDING_DIR contents do not match manifest SHA-256",
                code="MMF_SHARED_MISMATCH",
            )

    verification = _verify_recovery_bundle_contents(resolved_bundle)
    if verification["portfolio"]["schema_version"] != manifest["portfolio_schema_version"]:
        raise RecoveryVerificationError(
            "manifest portfolio_schema_version does not match portfolio.sqlite3",
            code="MANIFEST_TAMPERED",
        )
    if verification["portfolio"]["write_seq"] != manifest["portfolio_write_seq"]:
        raise RecoveryVerificationError(
            "manifest portfolio_write_seq does not match portfolio.sqlite3",
            code="MANIFEST_TAMPERED",
        )
    if verification["portfolio"]["database_id"] != manifest["portfolio_database_id"]:
        raise RecoveryVerificationError(
            "manifest portfolio_database_id does not match portfolio.sqlite3",
            code="MANIFEST_TAMPERED",
        )
    if verification["effects_cutover_date"] != manifest["effects_cutover_date"]:
        raise RecoveryVerificationError(
            "manifest effects_cutover_date does not match cash_flow_effects.sqlite3",
            code="MANIFEST_TAMPERED",
        )
    if verification["effects_database_id"] != manifest["effects_database_id"]:
        raise RecoveryVerificationError(
            "manifest effects_database_id does not match cash_flow_effects.sqlite3",
            code="MANIFEST_TAMPERED",
        )
    manifest_ver = manifest.get("verification")
    if not isinstance(manifest_ver, Mapping):
        raise RecoveryVerificationError(
            "manifest.json missing verification section",
            code="MANIFEST_TAMPERED",
        )
    for key in (
        "effects_cutover_date",
        "effects_database_id",
        "applying_count",
        "effect_chain_counts",
        "deleted_cash_flow_chains",
        "futu_receipts_checked",
        "nav_valuation_evidence_count",
        "nav_valuation_evidence_referenced_count",
        "compensation_jsonl_lines",
    ):
        if manifest_ver.get(key) != verification[key]:
            raise RecoveryVerificationError(
                f"manifest verification.{key} disagrees with actual bundle contents",
                code="MANIFEST_TAMPERED",
            )
    manifest_port = manifest_ver.get("portfolio")
    if not isinstance(manifest_port, Mapping):
        raise RecoveryVerificationError(
            "manifest.json missing verification.portfolio section",
            code="MANIFEST_TAMPERED",
        )
    for pkey in ("schema_version", "write_seq", "database_id"):
        if manifest_port.get(pkey) != verification["portfolio"][pkey]:
            raise RecoveryVerificationError(
                f"manifest verification.portfolio.{pkey} disagrees with portfolio.sqlite3",
                code="MANIFEST_TAMPERED",
            )
    return manifest, verification


def restore_consistent_recovery(
    *,
    from_dir: Path | str,
    target_data_dir: Path | str,
    verify_only: bool = True,
    confirm: bool = False,
    expected_manifest_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify and optionally restore a consistent recovery set into an empty target directory."""
    if not verify_only and not confirm:
        raise ValueError("restore apply mode requires confirm=True")

    source_dir = Path(from_dir).expanduser().resolve()
    if not source_dir.is_dir():
        raise RecoveryVerificationError(
            f"recovery set directory does not exist: {source_dir}",
            code="MISSING_RECOVERY_ARTIFACT",
        )

    target_dir = Path(target_data_dir).expanduser()
    if not target_dir.is_absolute():
        target_dir = Path.cwd() / target_dir
    if target_dir.exists():
        if not target_dir.is_dir() or any(target_dir.iterdir()):
            raise RecoveryVerificationError(
                f"restore target directory must be empty: {target_dir}",
                code="TARGET_DIR_NOT_EMPTY",
            )

    manifest, verification = _validate_manifest_and_files(
        source_dir,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    if verify_only:
        return {
            "success": True,
            "mode": "verify-only",
            "from_dir": str(source_dir),
            "target_data_dir": str(target_dir),
            "file_count": len(manifest["files"]),
            "portfolio_write_seq": manifest["portfolio_write_seq"],
            "verification": verification,
            "applied": False,
        }

    target_dir.mkdir(parents=True, exist_ok=True)
    files_spec = manifest["files"]
    copied: list[str] = []
    for rel_path, entry in sorted(files_spec.items()):
        src_file = source_dir / rel_path
        dst_file = target_dir / rel_path
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        if dst_file.suffix == ".sqlite3":
            os.chmod(dst_file, 0o600)
        with dst_file.open("rb") as handle:
            os.fsync(handle.fileno())
        actual_sha, actual_size = _sha256_file(dst_file)
        if actual_sha != entry["sha256"] or actual_size != int(entry["size_bytes"]):
            raise RecoveryVerificationError(
                f"post-copy verification failed for {rel_path}",
                code="MANIFEST_TAMPERED",
            )
        copied.append(rel_path)

    # Clear stale quality status artifact so operator runs `pm quality refresh`.
    stale_quality = target_dir / "quality" / "status.v1.json"
    stale_quality.unlink(missing_ok=True)

    return {
        "success": True,
        "mode": "apply",
        "from_dir": str(source_dir),
        "target_data_dir": str(target_dir),
        "restored_files": copied,
        "file_count": len(copied),
        "portfolio_write_seq": manifest["portfolio_write_seq"],
        "verification": verification,
        "applied": True,
        "quality_status_cleared": True,
        "next_step": "pm quality refresh",
    }


def _count_rows_in_tables(db_path: Path, tables: tuple[str, ...]) -> dict[str, int]:
    conn = _open_readonly(db_path)
    try:
        return {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables
        }
    finally:
        conn.close()


def _verify_empty_cold_start_retry(
    *,
    portfolio_path: Path,
    effects_path: Path,
    operation_path: Path,
    expected_cutover_date: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify that all 3 existing DBs are valid, empty cold-start databases for idempotent retry."""
    try:
        portfolio_info = verify_schema_readonly(portfolio_path)
    except Exception as exc:
        raise RecoveryVerificationError(
            f"existing portfolio.sqlite3 failed verification during init retry: {exc}",
            code="STORAGE_ALREADY_INITIALIZED",
        ) from exc
    if portfolio_info["write_seq"] != 0:
        raise RecoveryVerificationError(
            "cannot run cold-start init on non-zero portfolio.sqlite3 "
            f"(write_seq={portfolio_info['write_seq']})",
            code="STORAGE_ALREADY_INITIALIZED",
        )
    portfolio_counts = _count_rows_in_tables(portfolio_path, PORTFOLIO_BUSINESS_TABLES)
    non_empty_portfolio = {k: v for k, v in portfolio_counts.items() if v > 0}
    if non_empty_portfolio:
        raise RecoveryVerificationError(
            f"cannot run cold-start init on non-empty portfolio.sqlite3: {non_empty_portfolio}",
            code="STORAGE_ALREADY_INITIALIZED",
        )

    # Verify effects DB schema, cutover_date, and emptiness.
    from src.app.cash_flow_effect_store import verify_effects_schema_readonly
    from src.app.operation_state._schema import verify_operation_state_schema_readonly

    eff_conn = _open_readonly(effects_path)
    try:
        _verify_sqlite_pragmas(eff_conn, "cash_flow_effects.sqlite3")
        try:
            eff_meta = verify_effects_schema_readonly(
                eff_conn,
                label="cash_flow_effects.sqlite3",
            )
        except Exception as exc:
            raise RecoveryVerificationError(
                f"existing cash_flow_effects.sqlite3 schema invalid: {exc}",
                code="STORAGE_ALREADY_INITIALIZED",
            ) from exc
        stored_cutover = eff_meta["cutover_date"]
        if stored_cutover != expected_cutover_date:
            raise RecoveryVerificationError(
                f"existing cash_flow_effects.sqlite3 cutover_date mismatch: "
                f"database={stored_cutover!r}, requested={expected_cutover_date!r}",
                code="STORAGE_ALREADY_INITIALIZED",
            )
        effects_db_id = eff_meta["database_id"]
    except RecoveryVerificationError:
        raise
    except sqlite3.DatabaseError as exc:
        raise RecoveryVerificationError(
            f"existing cash_flow_effects.sqlite3 is invalid: {exc}",
            code="STORAGE_ALREADY_INITIALIZED",
        ) from exc
    finally:
        eff_conn.close()

    effects_counts = _count_rows_in_tables(effects_path, EFFECTS_DATA_TABLES)
    non_empty_effects = {k: v for k, v in effects_counts.items() if v > 0}
    if non_empty_effects:
        raise RecoveryVerificationError(
            f"cannot run cold-start init on non-empty cash_flow_effects.sqlite3: {non_empty_effects}",
            code="STORAGE_ALREADY_INITIALIZED",
        )

    # Verify operation state DB schema and emptiness.
    op_conn = _open_readonly(operation_path)
    try:
        _verify_sqlite_pragmas(op_conn, "pm_operation_state.sqlite3")
        try:
            verify_operation_state_schema_readonly(
                op_conn,
                label="pm_operation_state.sqlite3",
            )
        except Exception as exc:
            raise RecoveryVerificationError(
                f"existing pm_operation_state.sqlite3 schema invalid: {exc}",
                code="STORAGE_ALREADY_INITIALIZED",
            ) from exc
    except RecoveryVerificationError:
        raise
    except sqlite3.DatabaseError as exc:
        raise RecoveryVerificationError(
            f"existing pm_operation_state.sqlite3 is invalid: {exc}",
            code="STORAGE_ALREADY_INITIALIZED",
        ) from exc
    finally:
        op_conn.close()

    op_counts = _count_rows_in_tables(operation_path, OPERATION_DATA_TABLES)
    non_empty_op = {k: v for k, v in op_counts.items() if v > 0}
    if non_empty_op:
        raise RecoveryVerificationError(
            f"cannot run cold-start init on non-empty pm_operation_state.sqlite3: {non_empty_op}",
            code="STORAGE_ALREADY_INITIALIZED",
        )

    return portfolio_info, {"database_id": effects_db_id}


def init_sqlite_storage(
    *,
    cutover_date: str | date,
    data_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    effects_db_path: Optional[Path | str] = None,
    operation_db_path: Optional[Path | str] = None,
    confirm: bool = False,
    require_configured_cutover: bool = False,
) -> Dict[str, Any]:
    """Cold-start initialize all three SQLite databases (0600 permissions)."""
    from src.app.cash_flow_effect_store import (
        CashFlowEffectStore,
        parse_strict_iso_date,
    )
    from src.app.operation_state_store import OperationStateStore

    parsed_cutover = parse_strict_iso_date(cutover_date, label="cutover_date")
    configured_cutover = config.get("cash_flow.effects.cutover_date")
    if configured_cutover not in (None, ""):
        parsed_configured = parse_strict_iso_date(
            configured_cutover,
            label="configured cash_flow.effects.cutover_date",
        )
        if parsed_configured != parsed_cutover:
            raise RecoveryVerificationError(
                "configured cash_flow.effects.cutover_date differs from init argument: "
                f"configured={parsed_configured.isoformat()}, requested={parsed_cutover.isoformat()}",
                code="CUTOVER_DATE_MISMATCH",
            )
    elif require_configured_cutover:
        raise RecoveryVerificationError(
            "set cash_flow.effects.cutover_date in the unified config before initialization",
            code="CUTOVER_DATE_CONFIG_REQUIRED",
        )
    resolved_data_dir = (
        Path(data_dir).expanduser().resolve()
        if data_dir is not None
        else config.get_data_dir().resolve()
    )
    portfolio_path = (
        Path(db_path).expanduser().resolve()
        if db_path is not None
        else (
            resolved_data_dir / "portfolio.sqlite3"
            if data_dir is not None
            else config.get_sqlite_db_path().resolve()
        )
    )
    effects_path = (
        Path(effects_db_path).expanduser().resolve()
        if effects_db_path is not None
        else (
            resolved_data_dir / "cash_flow_effects.sqlite3"
            if data_dir is not None
            else CashFlowEffectStore.resolve_db_path().resolve()
        )
    )
    operation_path = (
        Path(operation_db_path).expanduser().resolve()
        if operation_db_path is not None
        else (
            resolved_data_dir / "pm_operation_state.sqlite3"
            if data_dir is not None
            else OperationStateStore.resolve_db_path().resolve()
        )
    )

    plan = {
        "backend": "sqlite",
        "cutover_date": parsed_cutover.isoformat(),
        "data_dir": str(resolved_data_dir),
        "portfolio_db": str(portfolio_path),
        "effects_db": str(effects_path),
        "operation_db": str(operation_path),
    }
    if not confirm:
        return {
            "success": True,
            "dry_run": True,
            "confirmed": False,
            **plan,
            "message": "Preview only; re-run with --confirm to initialize SQLite databases.",
        }

    resolved_data_dir.mkdir(parents=True, exist_ok=True)
    with host_quiesce_exclusive(data_dir=resolved_data_dir):
        db_paths = (
            ("portfolio_db", portfolio_path),
            ("effects_db", effects_path),
            ("operation_db", operation_path),
        )
        if len({path for _, path in db_paths}) != 3:
            raise RecoveryVerificationError(
                "SQLite initialization requires three distinct database paths",
                code="MIXED_STORAGE_STATE",
            )
        for label, path in db_paths:
            if path.exists() and path.is_dir():
                raise RecoveryVerificationError(
                    f"SQLite database path {label} is a directory: {path}",
                    code="MIXED_STORAGE_STATE",
                )

        existing = [label for label, path in db_paths if path.exists()]
        missing = [label for label, path in db_paths if not path.exists()]
        if existing and missing:
            raise RecoveryVerificationError(
                "refusing mixed/partial SQLite initialization: "
                f"existing={existing}, missing={missing}; "
                "restore a consistent recovery set or start from an empty directory",
                code="MIXED_STORAGE_STATE",
            )

        leftover = _find_leftover_cold_start_artifacts(
            resolved_data_dir,
            check_db_sidecars=() if existing else (portfolio_path, effects_path, operation_path),
        )
        if leftover:
            raise RecoveryVerificationError(
                "refusing cold-start SQLite initialization with leftover ledger/evidence artifacts: "
                f"{leftover}; remove or archive prior ledger state before initializing a new ledger",
                code="MIXED_STORAGE_STATE",
            )

        if len(existing) == 3:
            portfolio_init, effect_check = _verify_empty_cold_start_retry(
                portfolio_path=portfolio_path,
                effects_path=effects_path,
                operation_path=operation_path,
                expected_cutover_date=parsed_cutover.isoformat(),
            )
        else:
            storage = SqliteStorage(
                db_path=portfolio_path,
                data_dir=resolved_data_dir,
                auto_initialize=False,
                allow_uninitialized=True,
            )
            portfolio_init = storage.initialize()
            effect_store = CashFlowEffectStore.initialize(
                cutover_date=parsed_cutover,
                db_path=effects_path,
                data_dir=resolved_data_dir,
            )
            effect_check = effect_store.integrity_check()
            OperationStateStore(db_path=operation_path, data_dir=resolved_data_dir)

    for path in (portfolio_path, effects_path, operation_path):
        if path.exists():
            os.chmod(path, 0o600)

    return {
        "success": True,
        "dry_run": False,
        "confirmed": True,
        **plan,
        "portfolio_schema_version": portfolio_init["schema_version"],
        "portfolio_write_seq": portfolio_init["write_seq"],
        "portfolio_database_id": portfolio_init["database_id"],
        "effects_database_id": effect_check["database_id"],
    }
