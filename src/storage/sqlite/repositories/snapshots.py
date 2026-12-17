"""SQLite repository for holdings_snapshot with in-transaction atomic helpers."""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, Iterable, List
import uuid

from src.domain.snapshot_contracts import (
    SnapshotExactSetPlan,
    SnapshotSetActions,
    snapshot_business_key,
    snapshot_exact_record_payload,
    snapshot_row_payload,
)
from src.snapshot_models import HoldingSnapshot

from ..connection import (
    NumericDomainError,
    SqliteConnectionManager,
    canonical_decimal_text,
    decimal_scale,
    is_cash_like_holding,
    parse_strict_decimal,
    utc_now_iso,
    validate_contract_multiplier,
    validate_holding_quantity,
    validate_price_or_cost,
)
from ..migrations import bump_write_seq
from .accounts import ensure_account_in_tx


def _validate_snapshot_numeric_domains(snapshot: HoldingSnapshot) -> None:
    """Enforce bounded Decimal domain rules on every persisted holdings_snapshot row."""
    cash_like = is_cash_like_holding(snapshot.asset_id, None)
    validate_holding_quantity(
        snapshot.exact_quantity,
        is_cash_like=cash_like,
        field_name="quantity",
    )
    validate_price_or_cost(snapshot.exact_price, field_name="price", allow_zero=True)
    validate_price_or_cost(snapshot.exact_cny_price, field_name="cny_price", allow_zero=True)
    if snapshot.avg_cost is not None:
        validate_price_or_cost(snapshot.exact_avg_cost, field_name="avg_cost", allow_zero=True)
    if snapshot.contract_multiplier is not None:
        validate_contract_multiplier(
            snapshot.contract_multiplier,
            field_name="contract_multiplier",
        )
    mv = parse_strict_decimal(snapshot.exact_market_value_cny, field_name="market_value_cny")
    if decimal_scale(mv) > 2:
        raise NumericDomainError(
            "market_value_cny allows at most 2 decimal places",
            code="CASH_PRECISION_EXCEEDED",
            field="market_value_cny",
        )


def _row_to_snapshot_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "record_id": str(row["record_id"]),
        "as_of": str(row["as_of"]),
        "account": str(row["account"]),
        "asset_id": str(row["asset_id"]),
        "broker": str(row["broker"]),
        "quantity": row["quantity"],
        "currency": str(row["currency"]),
        "price": row["price"],
        "cny_price": row["cny_price"],
        "market_value_cny": row["market_value_cny"],
        "dedup_key": str(row["dedup_key"]),
        "asset_name": row["asset_name"],
        "avg_cost": row["avg_cost"],
        "contract_multiplier": (
            int(row["contract_multiplier"]) if row["contract_multiplier"] is not None else None
        ),
        "source": row["source"],
        "remark": row["remark"],
    }


def _row_to_snapshot(row: sqlite3.Row) -> HoldingSnapshot:
    return HoldingSnapshot(**_row_to_snapshot_dict(row))


def _snapshot_persisted_fields(snapshot: HoldingSnapshot) -> Dict[str, Any]:
    """Return exact SQLite column values (excluding record_id) for persistence and previews."""
    fields = {
        key: value
        for key, value in snapshot.model_dump(mode="python").items()
        if key != "record_id"
    }
    fields["quantity"] = canonical_decimal_text(snapshot.exact_quantity, field_name="quantity")
    fields["price"] = canonical_decimal_text(snapshot.exact_price, field_name="price")
    fields["cny_price"] = canonical_decimal_text(snapshot.exact_cny_price, field_name="cny_price")
    fields["market_value_cny"] = canonical_decimal_text(
        snapshot.exact_market_value_cny,
        field_name="market_value_cny",
    )
    fields["avg_cost"] = (
        canonical_decimal_text(snapshot.exact_avg_cost, field_name="avg_cost")
        if snapshot.exact_avg_cost is not None
        else None
    )
    return fields


def _changed_fields(current: HoldingSnapshot, desired: HoldingSnapshot) -> Dict[str, Any]:
    current_payload = snapshot_row_payload(current)
    desired_values = _snapshot_persisted_fields(desired)
    desired_payload = snapshot_row_payload(desired)
    return {
        field: desired_values[field]
        for field in desired_values
        if current_payload.get(field) != desired_payload.get(field)
    }


def list_snapshots_in_conn(
    conn: sqlite3.Connection,
    *,
    account: str,
    as_of: str,
) -> List[HoldingSnapshot]:
    rows = conn.execute(
        """
        SELECT * FROM holdings_snapshot
        WHERE account = ? AND as_of = ?
        """,
        (str(account), str(as_of)),
    ).fetchall()
    parsed: list[HoldingSnapshot] = []
    errors: list[str] = []
    for row in rows:
        record_id = str(row["record_id"] or "").strip()
        try:
            if not record_id:
                raise ValueError("record_id is required")
            parsed.append(_row_to_snapshot(row))
        except (TypeError, ValueError) as exc:
            errors.append(f"{record_id or '<missing-record-id>'}: {exc}")
    if errors:
        raise ValueError("invalid holdings_snapshot records: " + " | ".join(errors))
    parsed.sort(key=lambda item: snapshot_business_key(item) + (item.record_id or "",))
    return parsed


def apply_snapshot_actions_in_tx(
    conn: sqlite3.Connection,
    *,
    actions: SnapshotSetActions,
    current: Iterable[HoldingSnapshot],
    now_utc: str | None = None,
) -> Dict[str, Any]:
    """Execute creates, updates, and deletes inside an active BEGIN IMMEDIATE tx."""
    ts = now_utc or utc_now_iso()
    current_by_record_id = {str(row.record_id): row for row in current if row.record_id}
    created = 0
    updated = 0
    deleted = 0

    for record_id in actions.deletes:
        cursor = conn.execute(
            "DELETE FROM holdings_snapshot WHERE record_id = ?",
            (str(record_id),),
        )
        deleted += int(cursor.rowcount)

    for record_id, desired in actions.updates:
        _validate_snapshot_numeric_domains(desired)
        current_row = current_by_record_id.get(record_id)
        if current_row is None:
            raise ValueError(f"snapshot update record missing from fresh base: {record_id}")
        db_updates = _changed_fields(current_row, desired)
        if not db_updates:
            continue
        ensure_account_in_tx(conn, desired.account, now_utc=ts)
        set_clause = ", ".join(f"{col} = ?" for col in db_updates)
        cursor = conn.execute(
            f"UPDATE holdings_snapshot SET {set_clause} WHERE record_id = ?",
            [*db_updates.values(), str(record_id)],
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"snapshot update affected {cursor.rowcount} rows for {record_id}")
        updated += 1

    for desired in actions.creates:
        _validate_snapshot_numeric_domains(desired)
        ensure_account_in_tx(conn, desired.account, now_utc=ts)
        record_id = str(desired.record_id or "").strip() or f"snap_{uuid.uuid4().hex[:16]}"
        fields = _snapshot_persisted_fields(desired)
        conn.execute(
            """
            INSERT INTO holdings_snapshot(
                record_id, as_of, account, asset_id, broker,
                quantity, currency, price, cny_price, market_value_cny,
                dedup_key, asset_name, avg_cost, contract_multiplier,
                source, remark, created_at_utc, imported_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                fields["as_of"],
                fields["account"],
                fields["asset_id"],
                fields["broker"],
                fields["quantity"],
                fields["currency"],
                fields["price"],
                fields["cny_price"],
                fields["market_value_cny"],
                fields["dedup_key"],
                fields["asset_name"],
                fields["avg_cost"],
                fields["contract_multiplier"],
                fields["source"],
                fields["remark"],
                ts,
                None,
            ),
        )
        created += 1

    return {
        "dry_run": False,
        "created": created,
        "updated": updated,
        "deleted": deleted,
        "unchanged": actions.unchanged,
    }


class SqliteSnapshotsRepository:
    """Fresh reads and deterministic exact-set writes for SQLite holdings_snapshot."""

    def __init__(self, conn_manager: SqliteConnectionManager) -> None:
        self._conn_manager = conn_manager

    def list_holding_snapshots_fresh(
        self,
        *,
        account: str,
        as_of: str,
    ) -> List[HoldingSnapshot]:
        with self._conn_manager.read_connection() as conn:
            return list_snapshots_in_conn(conn, account=account, as_of=as_of)

    def list_holding_snapshots_raw_since(
        self,
        *,
        account: str,
        start_as_of: str,
    ) -> List[Dict[str, Any]]:
        with self._conn_manager.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM holdings_snapshot
                WHERE account = ? AND as_of >= ?
                ORDER BY as_of ASC, asset_id ASC, broker ASC
                """,
                (str(account), str(start_as_of)),
            ).fetchall()
        result: list[Dict[str, Any]] = []
        for row in rows:
            snap = _row_to_snapshot(row)
            result.append(snapshot_exact_record_payload(snap))
        return result

    def apply_holding_snapshot_actions(
        self,
        *,
        actions: SnapshotSetActions,
        current: Iterable[HoldingSnapshot],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        for desired in actions.creates:
            _validate_snapshot_numeric_domains(desired)
        for _record_id, desired in actions.updates:
            _validate_snapshot_numeric_domains(desired)
        current_list = list(current)
        current_by_record_id = {str(row.record_id): row for row in current_list if row.record_id}
        creates_preview = [{"fields": _snapshot_persisted_fields(row)} for row in actions.creates]
        updates_preview: list[dict[str, Any]] = []
        for record_id, desired in actions.updates:
            current_row = current_by_record_id.get(record_id)
            if current_row is None:
                raise ValueError(f"snapshot update record missing from fresh base: {record_id}")
            changed = _changed_fields(current_row, desired)
            if changed:
                updates_preview.append({"record_id": record_id, "fields": changed})
        deletes_preview = list(actions.deletes)
        if dry_run:
            return {
                "dry_run": True,
                "to_create": len(creates_preview),
                "to_update": len(updates_preview),
                "to_delete": len(deletes_preview),
                "unchanged": actions.unchanged,
                "create_sample": creates_preview[:3],
                "update_sample": updates_preview[:3],
                "delete_sample": deletes_preview[:3],
            }

        with self._conn_manager.write_transaction() as conn:
            outcome = apply_snapshot_actions_in_tx(
                conn,
                actions=actions,
                current=current_list,
            )
            if outcome["created"] or outcome["updated"] or outcome["deleted"]:
                bump_write_seq(conn)
            return outcome

    def batch_upsert_holding_snapshots(
        self,
        snapshots: List[HoldingSnapshot],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        if not snapshots:
            return {"created": 0, "updated": 0, "dry_run": dry_run}
        for snap in snapshots:
            _validate_snapshot_numeric_domains(snap)
        any_snapshot = snapshots[0]
        current = self.list_holding_snapshots_fresh(
            account=any_snapshot.account,
            as_of=any_snapshot.as_of,
        )
        plan = SnapshotExactSetPlan.build(
            account=any_snapshot.account,
            as_of=any_snapshot.as_of,
            target_digest="0" * 64,
            before=current,
            desired=snapshots,
        )
        actions = plan.residual_actions(current)
        upsert_actions = SnapshotSetActions(
            creates=actions.creates,
            updates=actions.updates,
            deletes=(),
            unchanged=actions.unchanged,
        )
        return self.apply_holding_snapshot_actions(
            actions=upsert_actions,
            current=current,
            dry_run=dry_run,
        )
