"""SQLite read-only archive repository for transactions_archive."""
from __future__ import annotations

from datetime import date
import sqlite3
from typing import Any, List, NoReturn, Optional

from src.feishu.errors import LegacyReadOnlyError
from src.models import ArchivedTransaction, Transaction

from ..connection import SqliteConnectionManager


def _row_to_archived_transaction(row: sqlite3.Row) -> ArchivedTransaction:
    payload = {
        "record_id": row["record_id"],
        "request_id": row["request_id"],
        "dedup_key": row["dedup_key"],
        "tx_date": row["tx_date"],
        "tx_type": row["tx_type"],
        "asset_id": row["asset_id"],
        "account": row["account"],
        "quantity": row["quantity"],
        "price": row["price"],
        "currency": row["currency"],
        "asset_name": row["asset_name"],
        "asset_type": row["asset_type"],
        "market": row["market"],
        "amount": row["amount"],
        "fee": row["fee"],
        "remark": row["remark"],
    }
    return ArchivedTransaction.model_validate(payload)


class SqliteTransactionsRepository:
    """Read-only archive access + write tombstones matching FeishuStorage."""

    def __init__(self, conn_manager: SqliteConnectionManager) -> None:
        self._conn_manager = conn_manager

    def add_transaction(self, _tx: Transaction) -> NoReturn:
        raise LegacyReadOnlyError(table="transactions", operation="create")

    def delete_transaction_by_record_id(self, _record_id: str) -> NoReturn:
        raise LegacyReadOnlyError(table="transactions", operation="delete")

    def get_transaction(self, record_id: str) -> Optional[ArchivedTransaction]:
        cleaned = str(record_id or "").strip()
        if not cleaned:
            return None
        with self._conn_manager.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM transactions_archive WHERE record_id = ?",
                (cleaned,),
            ).fetchone()
        return _row_to_archived_transaction(row) if row is not None else None

    def get_transactions(
        self,
        account: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        tx_type: Optional[str] = None,
    ) -> List[ArchivedTransaction]:
        clauses: list[str] = []
        params: list[Any] = []
        if account:
            clauses.append("account = ?")
            params.append(str(account))
        if tx_type:
            clauses.append("tx_type = ?")
            params.append(str(tx_type))
        if start_date:
            clauses.append("tx_date >= ?")
            params.append(start_date.strftime("%Y-%m-%d"))
        if end_date:
            clauses.append("tx_date <= ?")
            params.append(end_date.strftime("%Y-%m-%d"))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._conn_manager.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM transactions_archive{where}",
                params,
            ).fetchall()
        transactions = [_row_to_archived_transaction(row) for row in rows]
        transactions.sort(key=lambda item: item.tx_date, reverse=True)
        return transactions

    def find_archived_transaction_by_request_id(
        self,
        *,
        account: str,
        request_id: str,
    ) -> Optional[ArchivedTransaction]:
        if not isinstance(account, str) or not account.strip():
            raise ValueError("archive transaction lookup requires nonblank account")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("archive transaction lookup requires nonblank request_id")
        with self._conn_manager.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM transactions_archive WHERE account = ? AND request_id = ?",
                (account, request_id),
            ).fetchall()
        matches = [_row_to_archived_transaction(row) for row in rows]
        if len(matches) > 1:
            raise ValueError(
                "transaction archive business key is ambiguous: "
                f"account={account}, request_id={request_id}, matches={len(matches)}"
            )
        return matches[0] if matches else None
