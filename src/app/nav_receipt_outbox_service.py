"""Durable delivery for consolidated NAV receipts."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional
from uuid import uuid4

from src import config
from src.process_lock import host_quiesce_shared, resolve_quiesce_data_dir

from .nav_history_receipt_service import NavHistoryReceiptService
from .operation_state_store import OperationStateStore
from .receipt_delivery import receipt_outcome


class NavReceiptOutboxService:
    def __init__(
        self,
        *,
        store: Optional[OperationStateStore] = None,
        sender: Optional[Any] = None,
    ):
        self.store = store or OperationStateStore()
        self.sender = sender or NavHistoryReceiptService()

    def _quiesce_data_dir(self) -> Path:
        quiesce_fn = getattr(self.store, "_quiesce_data_dir", None)
        if callable(quiesce_fn):
            return Path(quiesce_fn())
        db_path = getattr(self.store, "db_path", None)
        store_root = Path(db_path).parent if isinstance(db_path, (Path, str)) else None
        return resolve_quiesce_data_dir(store_root)

    def enqueue_and_dispatch(self, job_result: Dict[str, Any]) -> Dict[str, Any]:
        if bool(job_result.get("dry_run", True)):
            return self.sender.send(job_result)
        run_id = str(job_result.get("run_id") or "").strip()
        if not run_id:
            raise ValueError("real NAV receipt requires run_id")
        receipt_key = f"nav:{run_id}"
        with host_quiesce_shared(data_dir=self._quiesce_data_dir()):
            self.store.enqueue_nav_receipt(
                receipt_key=receipt_key,
                payload=dict(job_result),
            )
            result = self.dispatch_pending(limit=1, receipt_key=receipt_key)
        if result["results"]:
            return result["results"][0]
        row = self.store.get_nav_receipt(receipt_key)
        if row and row.get("status") == "sent":
            return {
                "success": True,
                "status": "sent",
                "channel": "feishu",
                "bot": "刘看山",
                "receipt_key": receipt_key,
                "message_id": row.get("message_id"),
                "deduplicated": True,
            }
        if (row and row.get("status") == "unknown") or result.get("unknown", 0) > 0:
            return {
                "success": False,
                "status": "unknown",
                "delivery_state": "unknown",
                "channel": "feishu",
                "bot": "刘看山",
                "receipt_key": receipt_key,
                "error": (row or {}).get("last_error") or "delivery could not be confirmed",
            }
        return {
            "success": False,
            "status": "queued",
            "channel": "feishu",
            "bot": "刘看山",
            "receipt_key": receipt_key,
            "error": (row or {}).get("last_error") or result.get("error") or "receipt is waiting for retry",
        }

    def dispatch_pending(
        self,
        *,
        limit: int = 100,
        receipt_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        with host_quiesce_shared(data_dir=self._quiesce_data_dir()):
            return self._dispatch_pending_quiesced(limit=limit, receipt_key=receipt_key)

    def _dispatch_pending_quiesced(
        self,
        *,
        limit: int = 100,
        receipt_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            notifications_enabled = config.feishu_notifications_enabled()
        except ValueError as exc:
            unknown = self.store.nav_receipt_unknown_summary(limit=limit, receipt_key=receipt_key)
            return {
                "success": False,
                "status": "failed",
                "error": str(exc),
                "attempted": 0,
                "sent": 0,
                "failed": 0,
                **unknown,
                "results": [],
            }
        if not notifications_enabled:
            unknown = self.store.nav_receipt_unknown_summary(limit=limit, receipt_key=receipt_key)
            return {
                "success": unknown["unknown"] == 0,
                "status": "skipped",
                "reason": "notifications_disabled",
                "attempted": 0,
                "sent": 0,
                "failed": 0,
                **unknown,
                "results": [],
            }
        claim_id = uuid4().hex
        rows = self.store.claim_due_nav_receipts(
            limit=limit,
            receipt_key=receipt_key,
            claim_id=claim_id,
        )
        results = []
        sent = failed = 0
        for row in rows:
            self.store.start_nav_receipt_send(row["receipt_key"], claim_id=claim_id)
            try:
                delivery = dict(self.sender.send(dict(row["payload"])))
            except Exception as exc:
                delivery = {
                    "success": False,
                    "delivery_state": "unknown",
                    "error": str(exc) or exc.__class__.__name__,
                }
            # Keep the preexisting custom sender contract. An explicit
            # delivery_state always takes precedence over the legacy status.
            legacy_state = {"sent": "accepted", "failed": "failed"}.get(delivery.get("status"))
            outcome = receipt_outcome({"delivery_state": legacy_state, **delivery})
            success = outcome == "sent"
            try:
                self.store.mark_nav_receipt(
                    row["receipt_key"],
                    claim_id=claim_id,
                    success=success,
                    unknown=outcome == "unknown",
                    message_id=delivery.get("message_id"),
                    error=delivery.get("error"),
                )
            except Exception as exc:
                raise ReceiptDispatchStateUnknown(
                    receipt_key=row["receipt_key"],
                    delivery=delivery,
                    cause=exc,
                ) from exc
            result = {
                **delivery,
                "receipt_key": row["receipt_key"],
            }
            if outcome == "unknown":
                result.update(success=False, status="unknown", delivery_state="unknown")
            elif not success:
                result["status"] = "queued"
                result["queued"] = True
            sent += int(success)
            failed += int(outcome == "failed")
            results.append(result)
        unknown = self.store.nav_receipt_unknown_summary(limit=limit, receipt_key=receipt_key)
        return {
            "success": failed == 0 and unknown["unknown"] == 0,
            "attempted": len(rows),
            "sent": sent,
            "failed": failed,
            **unknown,
            "results": results,
        }


class ReceiptDispatchStateUnknown(RuntimeError):
    """The remote send was attempted but the local terminal state was not saved."""

    def __init__(
        self,
        *,
        receipt_key: str,
        delivery: Dict[str, Any],
        cause: Exception,
    ):
        self.receipt_key = receipt_key
        self.delivery = dict(delivery)
        super().__init__(
            "NAV receipt delivery state is unknown after send attempt: "
            f"{receipt_key}: {str(cause) or cause.__class__.__name__}"
        )
