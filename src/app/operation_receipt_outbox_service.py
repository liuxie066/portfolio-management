"""Durable dispatch for typed operation receipts."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, Optional
from uuid import uuid4

from src import config
from src.process_lock import host_quiesce_shared, resolve_quiesce_data_dir

from .cash_flow_receipt_service import CashFlowReceiptService
from .holdings_receipt_service import HoldingsReceiptService
from .operation_state_store import OperationStateStore
from .receipt_delivery import receipt_outcome


class OperationReceiptOutboxService:
    def __init__(
        self,
        *,
        store: Optional[OperationStateStore] = None,
        renderers: Optional[Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = None,
        holdings_sender: Optional[HoldingsReceiptService] = None,
        cash_flow_sender: Optional[CashFlowReceiptService] = None,
    ) -> None:
        self.store = store or OperationStateStore()
        holding_sender = holdings_sender or HoldingsReceiptService()
        flow_sender = cash_flow_sender or CashFlowReceiptService()
        default_renderers = {
            receipt_type: (
                lambda payload, resolved_type=receipt_type: holding_sender.send(
                    resolved_type,
                    payload,
                )
            )
            for receipt_type in holding_sender.SUPPORTED_TYPES
        }
        default_renderers.update(
            {
                receipt_type: (
                    lambda payload, resolved_type=receipt_type: flow_sender.send(
                        resolved_type,
                        payload,
                    )
                )
                for receipt_type in flow_sender.SUPPORTED_TYPES
            }
        )
        self.renderers = renderers or default_renderers

    def _quiesce_data_dir(self) -> Path:
        quiesce_fn = getattr(self.store, "_quiesce_data_dir", None)
        if callable(quiesce_fn):
            return Path(quiesce_fn())
        return resolve_quiesce_data_dir()

    def dispatch_pending(
        self,
        *,
        limit: int = 100,
        receipt_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        with host_quiesce_shared(data_dir=self._quiesce_data_dir()):
            return self._dispatch_pending_quiesced(
                limit=limit,
                receipt_key=receipt_key,
            )

    def _dispatch_pending_quiesced(
        self,
        *,
        limit: int = 100,
        receipt_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            notifications_enabled = config.feishu_notifications_enabled()
        except ValueError as exc:
            self.store.expire_sending_operation_receipts(receipt_key=receipt_key)
            return {
                "success": False,
                "status": "failed",
                "error": str(exc),
                "attempted": 0,
                "sent": 0,
                "failed": 0,
                "unknown": 0,
                "results": [],
            }
        if not notifications_enabled:
            self.store.expire_sending_operation_receipts(receipt_key=receipt_key)
            return {
                "success": True,
                "status": "skipped",
                "reason": "notifications_disabled",
                "attempted": 0,
                "sent": 0,
                "failed": 0,
                "unknown": 0,
                "results": [],
            }
        claim_id = uuid4().hex
        rows = self.store.claim_due_operation_receipts(
            limit=limit,
            receipt_key=receipt_key,
            claim_id=claim_id,
        )
        results = []
        counts = {"sent": 0, "failed": 0, "unknown": 0}
        for row in rows:
            self.store.start_operation_receipt_send(
                receipt_key=row["receipt_key"],
                claim_id=claim_id,
            )
            renderer = self.renderers.get(row["receipt_type"])
            if renderer is None:
                delivery = {
                    "success": False,
                    "delivery_state": "failed",
                    "status": "failed",
                    "error": f"no renderer for {row['receipt_type']}",
                }
            else:
                try:
                    delivery = dict(renderer(dict(row["payload"])))
                except Exception as exc:
                    delivery = {
                        "success": False,
                        "delivery_state": "unknown",
                        "status": "unknown",
                        "error": str(exc) or exc.__class__.__name__,
                    }
            outcome = receipt_outcome(delivery)
            try:
                self.store.mark_operation_receipt(
                    receipt_key=row["receipt_key"],
                    claim_id=claim_id,
                    outcome=outcome,
                    message_id=delivery.get("message_id"),
                    error=delivery.get("error"),
                )
            except Exception as exc:
                raise OperationReceiptDispatchStateUnknown(
                    receipt_key=row["receipt_key"],
                    delivery=delivery,
                    cause=exc,
                ) from exc
            counts[outcome] += 1
            results.append(
                {
                    **delivery,
                    "status": outcome,
                    "receipt_key": row["receipt_key"],
                    "receipt_type": row["receipt_type"],
                }
            )
        return {
            "success": counts["failed"] == 0 and counts["unknown"] == 0,
            "attempted": len(rows),
            **counts,
            "results": results,
        }

    def resolve_unknown(
        self,
        *,
        receipt_key: str,
        decision: str,
        operator_context: Dict[str, Any],
    ) -> Dict[str, Any]:
        self.store.resolve_operation_receipt(
            receipt_key=receipt_key,
            decision=decision,
            operator_context=operator_context,
        )
        return {
            "success": True,
            "receipt_key": receipt_key,
            "decision": decision,
            "receipt": self.store.get_operation_receipt(receipt_key),
        }


class OperationReceiptDispatchStateUnknown(RuntimeError):
    def __init__(
        self,
        *,
        receipt_key: str,
        delivery: Dict[str, Any],
        cause: Exception,
    ) -> None:
        self.receipt_key = receipt_key
        self.delivery = dict(delivery)
        super().__init__(
            "operation receipt delivery state is unknown after send attempt: "
            f"{receipt_key}: {str(cause) or cause.__class__.__name__}"
        )


__all__ = [
    "OperationReceiptOutboxService",
    "OperationReceiptDispatchStateUnknown",
]
