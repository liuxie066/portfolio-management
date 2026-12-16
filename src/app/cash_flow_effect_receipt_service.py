"""Best-effort Feishu delivery for durable cash-flow effect receipts."""
from __future__ import annotations

from pathlib import Path
import shlex
from typing import Any, Callable, Dict, Optional

from src import config
from src.app.notification_shells import render_receipt
from src.feishu.errors import FeishuMessageNotSent
from src.feishu_client import FeishuClient
from src.process_lock import host_quiesce_shared, process_lock, resolve_quiesce_data_dir

from .cash_flow_effect_store import CashFlowEffectStore
from .receipt_delivery import receipt_outcome


class CashFlowEffectReceiptContractError(ValueError):
    """A durable receipt cannot be rendered and must not be retried."""


class CashFlowEffectReceiptService:
    """Drain the SQLite outbox without changing effect business outcomes."""

    SUPPORTED_TYPES = frozenset({
        "applied",
        "compensation_pending",
        "discovery",
        "record_only",
        "runtime_error",
        "runtime_recovered",
        "stale",
    })

    def __init__(
        self,
        *,
        store: CashFlowEffectStore,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
        open_id: Optional[str] = None,
        client_factory: Callable[..., Any] = FeishuClient,
    ):
        self.store = store
        try:
            notifications_enabled = config.feishu_notifications_enabled()
        except ValueError:
            notifications_enabled = False
        self.app_id = (
            app_id
            if app_id is not None
            else (config.get("feishu.agent.app_id") if notifications_enabled else None)
        )
        self.app_secret = (
            app_secret
            if app_secret is not None
            else (config.get("feishu.agent.app_secret") if notifications_enabled else None)
        )
        self.open_id = (
            open_id
            if open_id is not None
            else (config.get("feishu.agent.open_id") if notifications_enabled else None)
        )
        self.client_factory = client_factory

    def dispatch_pending(self, *, limit: int = 100) -> Dict[str, Any]:
        config_error: Optional[str] = None
        try:
            notifications_enabled = config.feishu_notifications_enabled()
        except ValueError as exc:
            config_error = str(exc)
            notifications_enabled = False
        db_path = self.store.db_path.resolve()
        quiesce_fn = getattr(self.store, "_quiesce_data_dir", None)
        quiesce_dir = (
            Path(quiesce_fn())
            if callable(quiesce_fn)
            else resolve_quiesce_data_dir(db_path.parent)
        )
        with (
            host_quiesce_shared(data_dir=quiesce_dir),
            process_lock(
                f"cash-flow-effect-receipts:{db_path}",
                data_dir=db_path.parent,
                quiesce=False,
            ),
        ):
            interrupted = self.store.recover_interrupted_receipt_sends()
            if config_error is not None:
                return {
                    "success": False,
                    "status": "failed",
                    "error": config_error,
                    "attempted": 0,
                    "sent": 0,
                    "failed": 0,
                    "invalid": 0,
                    "unknown": len(interrupted),
                    "interrupted_receipt_keys": interrupted,
                    "results": [],
                }
            if not notifications_enabled:
                return {
                    "success": not interrupted,
                    "status": "skipped",
                    "reason": "notifications_disabled",
                    "attempted": 0,
                    "sent": 0,
                    "failed": 0,
                    "invalid": 0,
                    "unknown": len(interrupted),
                    "interrupted_receipt_keys": interrupted,
                    "results": [],
                }
            rows = self.store.list_pending_receipts(limit=limit)
            sent = failed = invalid = unknown = 0
            results: list[Dict[str, Any]] = []
            for row in rows:
                result = self._send(row)
                outcome = receipt_outcome(result)
                success = outcome == "sent"
                retryable = outcome == "failed" and bool(result.get("retryable", True))
                self.store.mark_receipt(
                    row["receipt_key"],
                    success=success,
                    retryable=retryable,
                    unknown=outcome == "unknown",
                    message_id=result.get("message_id"),
                    error=result.get("error"),
                )
                if row.get("effect_id"):
                    event_type = (
                        "receipt_sent"
                        if success
                        else "receipt_unknown"
                        if outcome == "unknown"
                        else "receipt_failed"
                        if retryable
                        else "receipt_invalid"
                    )
                    self.store.append_event(
                        row["effect_id"],
                        event_type,
                        {
                            "receipt_key": row["receipt_key"],
                            "message_id": result.get("message_id"),
                            "error": result.get("error"),
                            "retryable": retryable,
                        },
                    )
                sent += int(success)
                failed += int(not success)
                invalid += int(result.get("status") == "invalid")
                unknown += int(outcome == "unknown")
                results.append({"receipt_key": row["receipt_key"], **result})
            return {
                "success": failed == 0 and not interrupted,
                "attempted": len(rows),
                "sent": sent,
                "failed": failed,
                "invalid": invalid,
                "unknown": unknown + len(interrupted),
                "interrupted_receipt_keys": interrupted,
                "results": results,
            }

    def _send(self, row: Dict[str, Any]) -> Dict[str, Any]:
        if row.get("receipt_type") in {"runtime_error", "runtime_recovered"}:
            payload = dict(row.get("payload") or {})
            payload["occurred_at"] = payload.get("occurred_at") or row.get("created_at")
            latest = self.store.latest_scan(scope=str(payload.get("scope") or "all"))
            payload["current_status"] = latest["status"] if latest else "unknown"
            if (
                latest
                and latest["status"] == "completed"
                and latest.get("completed_at")
                and payload.get("occurred_at")
                and (
                    latest["completed_at"] >= payload["occurred_at"]
                    or (
                        row["receipt_type"] == "runtime_recovered"
                        and latest["scan_run_id"] == (payload.get("scan_run_id") or row.get("scan_run_id"))
                    )
                )
            ):
                payload["recovered_at"] = latest["completed_at"]
                payload["recovery_scan_run_id"] = latest["scan_run_id"]
            row = {**row, "payload": payload}
        try:
            markdown = self.build_message(row)
        except CashFlowEffectReceiptContractError as exc:
            return {
                "success": False,
                "status": "invalid",
                "delivery_state": "failed",
                "retryable": False,
                "channel": "feishu",
                "bot": "刘看山",
                "error": str(exc),
            }
        missing = [
            key
            for key, value in (
                ("feishu.agent.app_id", self.app_id),
                ("feishu.agent.app_secret", self.app_secret),
                ("feishu.agent.open_id", self.open_id),
            )
            if not config.is_non_blank_str(value)
        ]
        if missing:
            return {
                "success": False,
                "status": "failed",
                "delivery_state": "failed",
                "channel": "feishu",
                "bot": "刘看山",
                "error": f"missing receipt config: {', '.join(missing)}",
            }
        try:
            client = self.client_factory(
                app_id=str(self.app_id),
                app_secret=str(self.app_secret),
            )
        except Exception as exc:
            return {
                "success": False,
                "status": "failed",
                "delivery_state": "failed",
                "channel": "feishu",
                "bot": "刘看山",
                "error": str(exc) or type(exc).__name__,
            }
        self.store.start_receipt_send(row["receipt_key"])
        try:
            response = client.send_post_message(
                open_id=str(self.open_id),
                markdown=markdown,
            )
            return {
                "success": True,
                "status": "sent",
                "delivery_state": "accepted",
                "channel": "feishu",
                "bot": "刘看山",
                "message_id": response.get("message_id"),
            }
        except Exception as exc:
            delivery_state = "failed" if isinstance(exc, FeishuMessageNotSent) else "unknown"
            return {
                "success": False,
                "status": delivery_state,
                "delivery_state": delivery_state,
                "channel": "feishu",
                "bot": "刘看山",
                "error": str(exc) or type(exc).__name__,
            }

    @staticmethod
    def build_message(row: Dict[str, Any]) -> str:
        receipt_type = str(row.get("receipt_type") or "unknown")
        if receipt_type not in CashFlowEffectReceiptService.SUPPORTED_TYPES:
            raise CashFlowEffectReceiptContractError(
                "unsupported cash-flow effect receipt_type: "
                f"{receipt_type}"
            )
        payload = dict(row.get("payload") or {})
        effect_id = payload.get("effect_id") or row.get("effect_id")
        if receipt_type == "discovery":
            kinds = set(payload.get("effect_kinds") or ())
            pending = payload.get("pending_count")
            discovery_type = (
                "Holdings 现金变动"
                if kinds == {"cash_holding_external_change"}
                else "Cash Flow / Holdings 发现"
                if "cash_holding_external_change" in kinds
                else "Cash Flow 发现"
            )
            status = (
                "✅ 已处理，无需操作" if pending == 0
                else "⚠️ 待逐条处理" if pending is not None
                else "ℹ️ 发现变化，处理状态请查询"
            )
            details = []
            for item in (payload.get("effects") or [])[:10]:
                amount = str(item.get("signed_amount"))
                if item.get("effect_kind") == "cash_holding_external_change":
                    before = item.get("last_confirmed_amount")
                    amount = f"余额 {before if before is not None else '未建立基线'} → {item.get('observed_amount')}"
                origin = (
                    "现金持仓" if item.get("effect_kind") == "cash_holding_external_change"
                    else "现金流" if item.get("effect_kind") == "cash_flow"
                    else "来源未记录"
                )
                details.append(
                    f"{item.get('effect_id')} · {origin} · {item.get('account')} · "
                    f"{item.get('flow_date')} · {item.get('broker')} · "
                    f"{item.get('currency')} {amount} · {item.get('state')}"
                )
            return render_receipt(
                title=str(payload.get("scope") or "all"),
                receipt_type=discovery_type,
                status=status,
                fields=[
                    (
                        "扫描",
                        payload.get("scan_digest") or row.get("scan_run_id") or "-",
                    ),
                    (
                        "变化",
                        f"新增 {payload.get('added', 0)}，"
                        f"修改 {payload.get('changed', 0)}，"
                        f"删除 {payload.get('deleted', 0)}，"
                        f"阻断 {payload.get('blocked', 0)}",
                    ),
                    ("处理", "无需操作" if pending == 0 else "pm cash-flow review"),
                ],
                sections=[
                    (
                        "变化明细（最多 10 条）" if pending == 0
                        else "变化明细（最多 10 条；待处理项：pm cash-flow review）",
                        details,
                    )
                ],
            )
        if receipt_type in {"runtime_error", "runtime_recovered"}:
            recovered = receipt_type == "runtime_recovered"
            current_recovered = bool(payload.get("recovered_at"))
            status = (
                "⚠️ 历史异常，当前已恢复" if not recovered and current_recovered
                else "⚠️ 历史恢复，当前再次异常"
                if recovered and payload.get("current_status") == "failed"
                else "✅ 已恢复" if recovered else "❌ 运行异常"
            )
            fields = [
                ("扫描", payload.get("scan_run_id") or row.get("scan_run_id") or "-"),
                ("发生时间（北京时间）", payload.get("occurred_at") or row.get("created_at") or "未记录"),
                ("当前状态", "已恢复" if current_recovered else "运行异常"
                 if payload.get("current_status") == "failed" else "未核实"),
                ("错误", payload.get("error") or "-"),
            ]
            if current_recovered:
                fields.extend([
                    ("恢复时间（北京时间）", payload["recovered_at"]),
                    ("恢复扫描", payload["recovery_scan_run_id"]),
                ])
            return render_receipt(
                title=str(payload.get("scope") or "all"),
                receipt_type="Cash Flow 扫描",
                status=status,
                fields=fields,
            )
        if receipt_type == "stale":
            correction_effect_id = payload.get("correction_effect_id")
            fields: list[tuple[str, Any]] = [
                ("Effect", effect_id or "-"),
                ("状态", payload.get("state") or "stale"),
            ]
            if correction_effect_id:
                fields.extend([
                    ("原因", "原 Effect 已处理，但 Cash Flow 事实随后变化"),
                    ("修正 Effect", correction_effect_id),
                    (
                        "下一步",
                        _effect_command(
                            "preview",
                            correction_effect_id,
                            suffix="--json",
                        ),
                    ),
                ])
            else:
                fields.append(("原因", "预览依据已变化，原确认不可继续使用"))
                if payload.get("provided_preview_hash"):
                    fields.append(("原预览", payload["provided_preview_hash"]))
                if payload.get("current_preview_hash"):
                    fields.append(("当前预览", payload["current_preview_hash"]))
                fields.append((
                    "下一步",
                    _effect_command("preview", effect_id, suffix="--json"),
                ))
            return render_receipt(
                title=str(payload.get("account") or "-"),
                receipt_type="Cash Flow 处理",
                status="⚠️ 需重新确认",
                fields=fields,
            )
        if receipt_type == "compensation_pending":
            target_count = _nonnegative_int(payload.get("target_count"))
            confirmed_count = _nonnegative_int(
                payload.get("confirmed_target_count")
            )
            if (
                target_count is not None
                and confirmed_count is not None
                and confirmed_count <= target_count
            ):
                scope = (
                    f"已确认 {confirmed_count}/{target_count}；"
                    f"未确认 {target_count - confirmed_count}"
                )
            else:
                scope = "未记录；以补偿任务为准"
            return render_receipt(
                title=str(payload.get("account") or "-"),
                receipt_type="Cash Flow 处理",
                status="❌ 可能部分写入",
                fields=[
                    ("Effect", effect_id or "-"),
                    ("状态", payload.get("state") or receipt_type),
                    ("错误", payload.get("error") or "未记录；请查看补偿任务"),
                    ("写入范围", scope),
                    (
                        "补偿任务",
                        payload.get("task_id")
                        or payload.get("compensation_task_id")
                        or "-",
                    ),
                    (
                        "下一步",
                        _effect_command(
                            "retry",
                            effect_id,
                            suffix="--confirm",
                        ),
                    ),
                ],
                sections=[
                    (
                        "未确认目标",
                        [
                            _cash_target_row(item)
                            for item in (
                                payload.get("unconfirmed_targets") or []
                            )
                            if isinstance(item, dict)
                        ],
                    ),
                ],
            )

        status = (
            "✅ 已处理"
            if receipt_type in {"applied", "record_only"}
            else "❌ 可能部分写入"
            if receipt_type == "compensation_pending"
            else "⚠️ 需重新确认"
        )
        targets = list(payload.get("targets") or [])
        befores = list(payload.get("befores") or [])
        if not befores and isinstance(payload.get("before"), dict):
            befores = [dict(payload["before"])]
        cash_rows = []
        for index, target in enumerate(targets):
            if not isinstance(target, dict):
                continue
            before = (
                befores[index]
                if index < len(befores) and isinstance(befores[index], dict)
                else {}
            )
            cash_rows.append(
                f"{target.get('account') or '-'} · "
                f"{target.get('broker') or '-'} · "
                f"{target.get('currency') or '-'} "
                f"{before.get('quantity', '0.00')} → "
                f"{target.get('quantity', '-')}"
            )
        return render_receipt(
            title=str(payload.get("account") or "-"),
            receipt_type="Cash Flow 处理",
            status=status,
            fields=[
                ("Effect", effect_id or "-"),
                ("状态", payload.get("state") or receipt_type),
                ("券商", payload.get("broker") or "-"),
                (
                    "事件",
                    f"{payload.get('flow_date') or '-'} · "
                    f"{payload.get('currency') or '-'} "
                    f"{payload.get('signed_amount') or '-'}",
                ),
                ("目标数", len(targets)),
                ("目标来源", payload.get("target_source") or "-"),
                ("Run", payload.get("run_id") or "-"),
                (
                    "补偿",
                    payload.get("task_id")
                    or payload.get("compensation_task_id")
                    or "-",
                ),
            ],
            sections=[
                ("现金目标", cash_rows),
                ("告警", list(payload.get("warnings") or [])),
            ],
        )


def _effect_command(action: str, effect_id: Any, *, suffix: str) -> str:
    value = str(effect_id or "").strip()
    if not value:
        return "pm cash-flow review --json"
    return (
        f"pm cash-flow effects {action} --effect-id {shlex.quote(value)} "
        f"{suffix}"
    )


def _nonnegative_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _cash_target_row(target: Dict[str, Any]) -> str:
    identity = " · ".join(
        str(target.get(key) or "-")
        for key in ("account", "broker", "asset_id")
    )
    quantity = target.get("quantity")
    return identity if quantity is None else f"{identity} → {quantity}"


__all__ = ["CashFlowEffectReceiptService"]
