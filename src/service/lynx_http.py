"""Standardized /api/lynx/v1/* HTTP read/write router, lossless Decimal schemas, and error envelope."""
from __future__ import annotations

import calendar
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import json
from typing import Annotated, Any, Callable, Literal, Mapping, Optional, Union

from fastapi import APIRouter, Body, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from src.app.account_group_service import AccountGroupError
from src.app.cash_flow_api_service import CashFlowApiError
from src.app.cash_flow_effect_service import CashFlowEffectConflictError
from src.app.cash_flow_effect_store import CashFlowEffectStore, KNOWN_STATES
from src.app.cash_flow_fx_confirmation import evaluate_cash_flow_fx_confirmation
from src.app.manual_holding_service import ManualHoldingError
from src.app.operation_state._fx_confirmation_mixin import FXConfirmationConflictError
from src.app.operation_state_store import OperationStateStore
from src.domain.broker_policy import BrokerPolicyError
from src.domain.cash_flow_contracts import (
    CASH_FLOW_MONEY_QUANT,
    cash_flow_generated_fingerprint,
    derive_cash_flow_dataset_rows,
    parse_cash_flow_date,
)
from src.domain.holding_mutations import HoldingMutationConflictError
from src.domain.holding_values import canonical_holding_number
from src.models import MONEY_QUANT
from src.service.application import PortfolioService
from src.service.auth import (
    LYNX_API_PREFIX,
    LynxAuthError,
    LynxPrincipal,
    PM_LYNX_API_VERSION,
    build_lynx_error_response,
    lynx_response_headers,
    require_lynx_scope,
)
from src.storage.protocol import StorageError, UnsupportedStorageOperationError
from src.storage.sqlite.connection import NumericDomainError
from src.storage.sqlite.repositories.holdings import (
    _is_avg_cost_projection_lossy,
    _is_float_lossy,
)
from src.time_utils import bj_today


_UNSET = object()
_RETURN_PCT_QUANT = Decimal("0.0001")
_ACCOUNT_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
_RECORD_ID_PATTERN = r"^[A-Za-z0-9_.:|-]{1,128}$"
_DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"
_MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


def _validate_lossless_decimal_input(value: Any) -> Union[str, int]:
    """Accept exact Decimal strings or integers; reject IEEE-754 floats and booleans."""
    if isinstance(value, bool):
        raise ValueError("decimal field must be a string or integer, not bool")
    if isinstance(value, float):
        raise ValueError(
            "decimal field must be encoded as a string or integer; JSON float is rejected to prevent precision loss"
        )
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("decimal field must be finite")
        return canonical_holding_number(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("decimal string must be non-empty")
        try:
            parsed = Decimal(text)
        except (InvalidOperation, ValueError):
            raise ValueError(f"invalid decimal string: {value!r}") from None
        if not parsed.is_finite():
            raise ValueError("decimal field must be finite")
        return text
    raise ValueError("decimal field must be a string or integer")


DecimalInput = Annotated[
    Union[StrictStr, StrictInt],
    BeforeValidator(_validate_lossless_decimal_input),
]


def _json_lossless(value: Any) -> Any:
    """Recursively convert Decimal/date/datetime values into lossless JSON primitives."""
    if isinstance(value, Decimal):
        return canonical_holding_number(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _json_lossless(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_lossless(item) for item in value]
    return value


def _lynx_json(payload: dict[str, Any], *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=_json_lossless(payload),
        headers=lynx_response_headers(),
    )


def _service(request: Request) -> PortfolioService:
    return request.app.state.portfolio_service


def _now_utc_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


# ========== OpenAPI / Transport Schemas ==========


class LynxErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    success: Literal[False]
    error_code: str
    message: str
    request_id: str
    details: dict[str, Any] = Field(default_factory=dict)


class LynxBaseResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    success: Literal[True]


class LynxHealthResponse(LynxBaseResponse):
    status: Literal["ok"]
    service: str
    api_version: Literal["portfolio.lynx.v1"]
    storage_backend: str
    quiescing: bool
    retrieved_at_utc: str


class CreateAccountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=64, pattern=_ACCOUNT_ID_PATTERN)
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    account_kind: Literal["standard", "broker_synced", "manual", "archived"] = "standard"
    base_currency: str = Field(default="CNY", min_length=3, max_length=5)
    sync_mode: Optional[Literal["futu_opend", "manual", "hybrid"]] = None
    nav_enabled: StrictBool = True
    start_year: Optional[StrictInt] = Field(default=None, ge=1990, le=2100)
    notes: Optional[str] = Field(default=None, max_length=2000)
    reason: Optional[str] = Field(default=None, max_length=500)


class PatchAccountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    account_kind: Optional[Literal["standard", "broker_synced", "manual", "archived"]] = None
    base_currency: Optional[str] = Field(default=None, min_length=3, max_length=5)
    sync_mode: Optional[Literal["futu_opend", "manual", "hybrid"]] = None
    nav_enabled: Optional[StrictBool] = None
    start_year: Optional[StrictInt] = Field(default=None, ge=1990, le=2100)
    status: Optional[Literal["active", "archived"]] = None
    notes: Optional[str] = Field(default=None, max_length=2000)
    confirm: StrictBool = False
    reason: Optional[str] = Field(default=None, max_length=500)


class CreateGroupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    account_ids: list[str] = Field(default_factory=list, max_length=100)
    group_id: Optional[str] = Field(default=None, min_length=1, max_length=64)
    description: Optional[str] = Field(default=None, max_length=1000)
    display_order: StrictInt = 0
    reason: Optional[str] = Field(default=None, max_length=500)


class PatchGroupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    description: Optional[str] = Field(default=None, max_length=1000)
    display_order: Optional[StrictInt] = None
    archived: Optional[StrictBool] = None
    account_ids: Optional[list[str]] = Field(default=None, max_length=100)
    reason: Optional[str] = Field(default=None, max_length=500)


class DeleteGroupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool = False
    reason: Optional[str] = Field(default=None, max_length=500)


class AdhocGroupOverviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ids: list[str] = Field(min_length=1, max_length=100)
    price_timeout: StrictInt = Field(default=30, ge=1, le=300)
    include_cash: StrictBool = True


class CreateHoldingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    broker: str = Field(min_length=1, max_length=128)
    asset_id: str = Field(min_length=1, max_length=128)
    asset_name: str = Field(min_length=1, max_length=256)
    asset_type: str = Field(min_length=1, max_length=32)
    quantity: DecimalInput
    currency: str = Field(min_length=3, max_length=5)
    avg_cost: Optional[DecimalInput] = None
    contract_multiplier: Optional[StrictInt] = Field(default=None, ge=1, le=1_000_000)
    asset_class: Optional[str] = None
    industry: Optional[str] = None
    tag: list[str] = Field(default_factory=list, max_length=64)
    snapshot_as_of: Optional[str] = Field(default=None, pattern=_DATE_PATTERN)
    dry_run: StrictBool = True
    confirm: StrictBool = False
    reason: Optional[str] = Field(default=None, max_length=500)


class PatchHoldingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: StrictInt = Field(ge=1)
    quantity: Optional[DecimalInput] = None
    avg_cost: Optional[DecimalInput] = None
    contract_multiplier: Optional[StrictInt] = Field(default=None, ge=1, le=1_000_000)
    asset_name: Optional[str] = Field(default=None, min_length=1, max_length=256)
    asset_type: Optional[str] = Field(default=None, min_length=1, max_length=32)
    broker: Optional[str] = Field(default=None, min_length=1, max_length=128)
    currency: Optional[str] = Field(default=None, min_length=3, max_length=5)
    asset_class: Optional[str] = None
    industry: Optional[str] = None
    tag: Optional[list[str]] = Field(default=None, max_length=64)
    snapshot_as_of: Optional[str] = Field(default=None, pattern=_DATE_PATTERN)
    dry_run: StrictBool = True
    confirm: StrictBool = False
    reason: Optional[str] = Field(default=None, max_length=500)


class BatchSnapshotItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1, max_length=128)
    asset_name: str = Field(min_length=1, max_length=256)
    asset_type: str = Field(min_length=1, max_length=32)
    quantity: DecimalInput
    currency: str = Field(min_length=3, max_length=5)
    avg_cost: Optional[DecimalInput] = None
    contract_multiplier: Optional[StrictInt] = Field(default=None, ge=1, le=1_000_000)
    asset_class: Optional[str] = None
    industry: Optional[str] = None
    tag: list[str] = Field(default_factory=list, max_length=64)


class BatchSnapshotRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    broker: str = Field(min_length=1, max_length=128)
    items: list[BatchSnapshotItemRequest] = Field(max_length=10000)
    snapshot_as_of: str = Field(pattern=_DATE_PATTERN)
    zero_missing_in_broker: StrictBool = False
    dry_run: StrictBool = True
    confirm: StrictBool = False
    preview_hash: Optional[str] = Field(default=None, max_length=128)
    reason: Optional[str] = Field(default=None, max_length=500)


class CreateCashFlowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(min_length=1, max_length=64)
    broker: str = Field(min_length=1, max_length=128)
    flow_date: str = Field(pattern=_DATE_PATTERN)
    amount: DecimalInput
    currency: Literal["CNY", "USD", "HKD"]
    remark: Optional[str] = Field(default=None, max_length=500)
    exchange_rate: Optional[DecimalInput] = None
    rate_date: Optional[str] = Field(default=None, pattern=_DATE_PATTERN)
    rate_source: Optional[str] = Field(default=None, max_length=256)
    exchange_rate_evidence_type: Optional[str] = Field(default=None, max_length=64)
    client_request_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    dry_run: StrictBool = True
    confirm: StrictBool = False


class FxConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exchange_rate: DecimalInput
    rate_date: str = Field(pattern=_DATE_PATTERN)
    rate_source: str = Field(min_length=1, max_length=256)
    exchange_rate_evidence_type: str = Field(default="manual_supplement", max_length=64)
    dry_run: StrictBool = True
    confirm: StrictBool = False


class FutuPostingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: str = Field(min_length=1, max_length=256)
    posted_at: str = Field(min_length=1, max_length=64)


class PreviewEffectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external_action: Optional[Literal["apply_delta", "already_reflected"]] = None
    historical_apply: StrictBool = False
    futu_posting: Optional[FutuPostingInput] = None


class ConfirmEffectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_hash: str = ""
    confirm: StrictBool = False
    external_action: Optional[Literal["apply_delta", "already_reflected"]] = None
    historical_apply: StrictBool = False
    run_id: Optional[str] = Field(default=None, max_length=128)
    futu_posting: Optional[FutuPostingInput] = None


class RecoverEffectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: StrictBool = True
    confirm: StrictBool = False


class AccountFutuSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: StrictBool = True
    confirm: StrictBool = False
    allow_empty_stock_snapshot: StrictBool = False


_LYNX_VERSION_HEADER = {
    "X-PM-Lynx-API-Version": {
        "description": "Stable PM Lynx API version.",
        "schema": {"type": "string", "const": PM_LYNX_API_VERSION},
    },
    "Cache-Control": {
        "description": "Strict no-store cache directive.",
        "schema": {"type": "string", "const": "no-store"},
    },
}

LYNX_ERROR_ONLY_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": LynxErrorResponse, "headers": _LYNX_VERSION_HEADER},
    401: {"model": LynxErrorResponse, "headers": _LYNX_VERSION_HEADER},
    403: {"model": LynxErrorResponse, "headers": _LYNX_VERSION_HEADER},
    404: {"model": LynxErrorResponse, "headers": _LYNX_VERSION_HEADER},
    409: {"model": LynxErrorResponse, "headers": _LYNX_VERSION_HEADER},
    422: {"model": LynxErrorResponse, "headers": _LYNX_VERSION_HEADER},
    503: {"model": LynxErrorResponse, "headers": _LYNX_VERSION_HEADER},
}

LYNX_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"headers": _LYNX_VERSION_HEADER},
    **LYNX_ERROR_ONLY_RESPONSES,
}

LYNX_CREATED_201_RESPONSES: dict[int | str, dict[str, Any]] = {
    201: {"headers": _LYNX_VERSION_HEADER},
    **LYNX_ERROR_ONLY_RESPONSES,
}

LYNX_HOLDING_CREATE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"headers": _LYNX_VERSION_HEADER},
    201: {"model": LynxBaseResponse, "description": "Created", "headers": _LYNX_VERSION_HEADER},
    **LYNX_ERROR_ONLY_RESPONSES,
}

LYNX_CASH_FLOW_CREATE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"headers": _LYNX_VERSION_HEADER},
    201: {"model": LynxBaseResponse, "description": "Created", "headers": _LYNX_VERSION_HEADER},
    202: {
        "model": LynxBaseResponse,
        "description": "Accepted (pending effect scan)",
        "headers": _LYNX_VERSION_HEADER,
    },
    **LYNX_ERROR_ONLY_RESPONSES,
}


# ========== Exception-to-Envelope Mapping ==========


def _normalize_http_status(raw_status: int) -> int:
    if raw_status in {400, 401, 403, 404, 409, 422, 503}:
        return raw_status
    if raw_status == 501:
        return 503
    if 400 <= raw_status < 500:
        return raw_status
    return 503


def _call_lynx(fn: Callable[[], Any], *, default_status: int = 200) -> JSONResponse:
    """Invoke service boundary and map domain/service errors to a uniform Lynx error envelope."""
    from src.app.cash_flow_effect_store import EffectApplyingProtectedError

    try:
        result = fn()
    except LynxAuthError as exc:
        return exc.to_response()
    except (
        AccountGroupError,
        ManualHoldingError,
        CashFlowApiError,
        BrokerPolicyError,
        CashFlowEffectConflictError,
    ) as exc:
        return build_lynx_error_response(
            status_code=_normalize_http_status(exc.status_code),
            error_code=exc.code,
            message=str(exc),
            details=getattr(exc, "details", None),
        )
    except NumericDomainError as exc:
        return build_lynx_error_response(
            status_code=_normalize_http_status(exc.status_code),
            error_code=exc.code,
            message=str(exc),
            details={"field": exc.field} if exc.field else {},
        )
    except EffectApplyingProtectedError as exc:
        return build_lynx_error_response(
            status_code=409,
            error_code=getattr(exc, "code", "EFFECT_APPLYING_IN_PROGRESS"),
            message=str(exc),
            details={
                k: v
                for k, v in {
                    "effect_id": getattr(exc, "effect_id", None),
                    "effect_kind": getattr(exc, "effect_kind", None),
                    "record_id": getattr(exc, "record_id", None),
                }.items()
                if v is not None
            },
        )
    except FXConfirmationConflictError as exc:
        return build_lynx_error_response(
            status_code=409,
            error_code="FX_CONFIRMATION_CONFLICT",
            message=str(exc),
        )
    except HoldingMutationConflictError as exc:
        text = str(exc)
        return build_lynx_error_response(
            status_code=409,
            error_code=(
                "LOSSY_PRECISION_OVERWRITE"
                if "lossy float overwrite" in text.lower()
                else "HOLDING_MUTATION_CONFLICT"
            ),
            message=text,
        )
    except KeyError as exc:
        msg = exc.args[0] if exc.args else str(exc)
        return build_lynx_error_response(
            status_code=404,
            error_code="RESOURCE_NOT_FOUND",
            message=str(msg),
        )
    except UnsupportedStorageOperationError as exc:
        return build_lynx_error_response(
            status_code=503,
            error_code="UNSUPPORTED_STORAGE_BACKEND",
            message=str(exc),
        )
    except StorageError as exc:
        return build_lynx_error_response(
            status_code=503,
            error_code="STORAGE_UNAVAILABLE",
            message=str(exc),
        )
    except ValueError as exc:
        text = str(exc)
        lowered = text.lower()
        if "requires confirm=true" in lowered or "requires explicit confirm" in lowered:
            return build_lynx_error_response(
                status_code=400,
                error_code="CONFIRMATION_REQUIRED",
                message=text,
            )
        if "preview hash is stale" in lowered:
            return build_lynx_error_response(
                status_code=409,
                error_code="EFFECT_PREVIEW_STALE",
                message=text,
            )
        if (
            "cannot be previewed from state=" in lowered
            or "only the latest effect version" in lowered
            or "is not eligible" in lowered
            or "is not compensation_pending" in lowered
            or "scheduled effect cannot be previewed" in lowered
            or "preceding final nav is required" in lowered
            or "verified cash sync after the broker posting" in lowered
        ):
            return build_lynx_error_response(
                status_code=409,
                error_code="EFFECT_STATE_CONFLICT",
                message=text,
            )
        return build_lynx_error_response(
            status_code=422,
            error_code="INVALID_REQUEST",
            message=text,
        )
    except Exception:
        return build_lynx_error_response(
            status_code=503,
            error_code="LYNX_SERVICE_UNAVAILABLE",
            message="Lynx API request failed due to an internal or backend error",
        )

    if isinstance(result, JSONResponse):
        return result
    if isinstance(result, dict):
        if result.get("success") is False:
            message = str(result.get("error") or result.get("message") or "request failed")
            explicit_code = result.get("error_code") or result.get("code")
            explicit_status = result.get("status_code")
            if not explicit_code and not explicit_status and (
                "requires confirm=true" in message.lower()
                or "requires explicit confirm" in message.lower()
            ):
                code = "CONFIRMATION_REQUIRED"
                raw_status = 400
            else:
                code = str(explicit_code or "LYNX_SERVICE_UNAVAILABLE")
                raw_status = int(explicit_status or (400 if code == "INPUT_ERROR" else 503))
            return build_lynx_error_response(
                status_code=_normalize_http_status(raw_status),
                error_code=code,
                message=message,
                details=result.get("details") if isinstance(result.get("details"), dict) else {},
            )
        resolved_status = int(result.get("status_code") or default_status)
        envelope = result if result.get("success") is True else {"success": True, **result}
        return _lynx_json(envelope, status_code=resolved_status)
    return _lynx_json({"success": True, "data": result}, status_code=default_status)


# ========== Lossless Read-Only NAV / Independent Returns / Capital Facts Helpers ==========


_NAV_DECIMAL_COLS = (
    "total_value",
    "shares",
    "nav",
    "cash_value",
    "stock_value",
    "fund_value",
    "cn_stock_value",
    "us_stock_value",
    "hk_stock_value",
    "stock_weight",
    "cash_weight",
    "cash_flow",
    "share_change",
    "mtd_nav_change",
    "ytd_nav_change",
    "pnl",
    "mtd_pnl",
    "ytd_pnl",
)


def _read_nav_rows_lossless(storage: Any, account_id: str) -> list[dict[str, Any]]:
    """Read all nav_history rows for one account as lossless Decimal-string dicts (zero writes)."""
    if getattr(storage, "backend_name", None) == "sqlite" and hasattr(storage, "connection_manager"):
        with storage.connection_manager.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM nav_history
                WHERE account = ?
                ORDER BY date ASC
                """,
                (account_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item: dict[str, Any] = {
                "record_id": str(row["record_id"]),
                "account": str(row["account"]),
                "date": str(row["date"]),
            }
            for col in _NAV_DECIMAL_COLS:
                val = row[col]
                item[col] = canonical_holding_number(Decimal(str(val))) if val not in (None, "") else None
            raw_details = row["details_json"]
            if raw_details not in (None, ""):
                try:
                    parsed_details = json.loads(str(raw_details))
                except json.JSONDecodeError:
                    parsed_details = None
            else:
                parsed_details = None
            item["details"] = parsed_details
            item["finality"] = (
                parsed_details.get("finality")
                if isinstance(parsed_details, dict)
                else None
            )
            item["source_updated_at"] = row["source_updated_at"]
            item["updated_at_utc"] = row["updated_at_utc"]
            out.append(item)
        return out

    navs = sorted(
        (n for n in storage.get_nav_history(account_id, days=10000, fresh=True) if n.date is not None),
        key=lambda n: n.date,
    )
    fallback: list[dict[str, Any]] = []
    for nav in navs:
        item = {
            "record_id": getattr(nav, "record_id", None),
            "account": nav.account,
            "date": nav.date.isoformat(),
        }
        for col in _NAV_DECIMAL_COLS:
            val = getattr(nav, col, None)
            item[col] = canonical_holding_number(Decimal(str(val))) if val is not None else None
        details = dict(nav.details) if isinstance(getattr(nav, "details", None), Mapping) else None
        item["details"] = details
        item["finality"] = details.get("finality") if isinstance(details, dict) else None
        fallback.append(item)
    return fallback


def _compute_return_pct_decimal(start_nav: Decimal, end_nav: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = 80
        pct = ((end_nav - start_nav) / start_nav) * Decimal("100")
        return canonical_holding_number(pct.quantize(_RETURN_PCT_QUANT, rounding=ROUND_HALF_UP))


def _compute_independent_account_returns(
    nav_rows: list[dict[str, Any]],
    *,
    start_year: Optional[int] = None,
) -> dict[str, Any]:
    """Compute honest single-account MTD/YTD/since_inception returns; missing anchor -> unavailable."""
    if not nav_rows:
        return {
            "mtd": {"status": "unavailable", "reason": "nav_history_missing", "return_pct": None},
            "ytd": {"status": "unavailable", "reason": "nav_history_missing", "return_pct": None},
            "since_inception": {"status": "unavailable", "reason": "nav_history_missing", "return_pct": None},
        }

    parsed: list[tuple[date, Decimal, dict[str, Any]]] = []
    for row in nav_rows:
        if not row.get("date") or row.get("nav") in (None, ""):
            continue
        parsed.append((date.fromisoformat(row["date"]), Decimal(str(row["nav"])), row))
    parsed.sort(key=lambda item: item[0])
    if not parsed:
        return {
            "mtd": {"status": "unavailable", "reason": "nav_history_missing", "return_pct": None},
            "ytd": {"status": "unavailable", "reason": "nav_history_missing", "return_pct": None},
            "since_inception": {"status": "unavailable", "reason": "nav_history_missing", "return_pct": None},
        }

    latest_date, latest_nav, _ = parsed[-1]

    # MTD: strict previous-month anchor required
    prev_month = (latest_date.year - 1, 12) if latest_date.month == 1 else (latest_date.year, latest_date.month - 1)
    prev_month_candidates = [item for item in parsed if (item[0].year, item[0].month) == prev_month]
    if prev_month_candidates and prev_month_candidates[-1][1] > 0:
        anchor_date, anchor_nav, _ = prev_month_candidates[-1]
        mtd: dict[str, Any] = {
            "status": "ok",
            "period": latest_date.strftime("%Y-%m"),
            "anchor_date": anchor_date.isoformat(),
            "end_date": latest_date.isoformat(),
            "start_nav": canonical_holding_number(anchor_nav),
            "end_nav": canonical_holding_number(latest_nav),
            "return_pct": _compute_return_pct_decimal(anchor_nav, latest_nav),
        }
    else:
        mtd = {
            "status": "unavailable",
            "reason": "previous_month_anchor_missing",
            "period": latest_date.strftime("%Y-%m"),
            "return_pct": None,
        }

    # YTD: strict previous-year anchor required
    prev_year_candidates = [item for item in parsed if item[0].year == latest_date.year - 1]
    if prev_year_candidates and prev_year_candidates[-1][1] > 0:
        anchor_date, anchor_nav, _ = prev_year_candidates[-1]
        ytd: dict[str, Any] = {
            "status": "ok",
            "period": str(latest_date.year),
            "anchor_date": anchor_date.isoformat(),
            "end_date": latest_date.isoformat(),
            "start_nav": canonical_holding_number(anchor_nav),
            "end_nav": canonical_holding_number(latest_nav),
            "return_pct": _compute_return_pct_decimal(anchor_nav, latest_nav),
        }
    else:
        ytd = {
            "status": "unavailable",
            "reason": "previous_year_anchor_missing",
            "period": str(latest_date.year),
            "return_pct": None,
        }

    # Since inception: display scope driven by account.start_year when set (does not rewrite nav_history)
    if start_year is not None:
        resolved_start_year = int(start_year)
        period_start = date(resolved_start_year, 1, 1)
        base_cutoff = date(resolved_start_year - 1, 12, 31)
        if latest_date < period_start:
            since_inception = {
                "status": "unavailable",
                "reason": "display_period_nav_missing",
                "start_year": resolved_start_year,
                "return_pct": None,
            }
        else:
            base_candidates = [item for item in parsed if item[0] <= base_cutoff]
            if base_candidates and base_candidates[-1][1] > 0:
                anchor_date, anchor_nav, _ = base_candidates[-1]
                since_inception = {
                    "status": "ok",
                    "start_year": resolved_start_year,
                    "anchor_date": anchor_date.isoformat(),
                    "end_date": latest_date.isoformat(),
                    "start_nav": canonical_holding_number(anchor_nav),
                    "end_nav": canonical_holding_number(latest_nav),
                    "return_pct": _compute_return_pct_decimal(anchor_nav, latest_nav),
                }
            else:
                since_inception = {
                    "status": "unavailable",
                    "reason": "inception_anchor_missing",
                    "start_year": resolved_start_year,
                    "return_pct": None,
                }
    elif len(parsed) >= 2 and parsed[0][1] > 0 and parsed[-1][0] > parsed[0][0]:
        anchor_date, anchor_nav, _ = parsed[0]
        since_inception = {
            "status": "ok",
            "anchor_date": anchor_date.isoformat(),
            "end_date": latest_date.isoformat(),
            "start_nav": canonical_holding_number(anchor_nav),
            "end_nav": canonical_holding_number(latest_nav),
            "return_pct": _compute_return_pct_decimal(anchor_nav, latest_nav),
        }
    else:
        since_inception = {
            "status": "unavailable",
            "reason": "inception_anchor_missing",
            "return_pct": None,
        }

    return {
        "mtd": mtd,
        "ytd": ytd,
        "since_inception": since_inception,
    }


def _open_operation_store_readonly(operation_state_store: Optional[Any]) -> Optional[Any]:
    """Return a read-only OperationStateStore if backing DB exists, performing strictly zero writes."""
    if operation_state_store is not None:
        op_db_path = getattr(operation_state_store, "db_path", None)
        if op_db_path is None:
            return operation_state_store
        if op_db_path.exists():
            return OperationStateStore(db_path=op_db_path, read_only=True)
        return None
    op_db_path = OperationStateStore.resolve_db_path_read_only()
    if op_db_path.exists():
        return OperationStateStore(db_path=op_db_path, read_only=True)
    return None


def _compute_lossless_capital_facts_period(
    *,
    storage: Any,
    account_id: str,
    nav_rows: list[dict[str, Any]],
    period: Literal["mtd", "ytd"],
    as_of_month: str,
    today: date,
    operation_state_store: Optional[Any] = None,
) -> dict[str, Any]:
    """Strictly read-only 80-digit Decimal capital_facts (zero writes to operation_state DB)."""
    year_s, month_s = as_of_month.split("-", 1)
    target_start = date(int(year_s), int(month_s), 1)
    if target_start > date(today.year, today.month, 1):
        return {
            "status": "unavailable",
            "reason": "requested_month_in_future",
            "period": {"kind": period, "requested_as_of_month": as_of_month},
            "amounts": None,
        }
    target_end = date(
        target_start.year,
        target_start.month,
        calendar.monthrange(target_start.year, target_start.month)[1],
    )
    effective_end = min(target_end, today)
    dated_navs = [
        (date.fromisoformat(row["date"]), row)
        for row in nav_rows
        if row.get("date") and row.get("total_value") not in (None, "")
    ]
    dated_navs.sort(key=lambda item: item[0])

    ending_candidates = [item for item in dated_navs if target_start <= item[0] <= effective_end]
    if not ending_candidates:
        return {
            "status": "unavailable",
            "reason": "target_month_nav_missing",
            "period": {"kind": period, "requested_as_of_month": as_of_month},
            "amounts": None,
        }
    end_date, end_row = ending_candidates[-1]

    if period == "mtd":
        anchor_end = target_start - timedelta(days=1)
        anchor_start = date(anchor_end.year, anchor_end.month, 1)
        calendar_start = target_start
        missing_reason = "previous_month_anchor_missing"
    else:
        anchor_start = date(target_start.year - 1, 1, 1)
        anchor_end = date(target_start.year - 1, 12, 31)
        calendar_start = date(target_start.year, 1, 1)
        missing_reason = "previous_year_anchor_missing"

    anchor_candidates = [item for item in dated_navs if anchor_start <= item[0] <= anchor_end]
    if not anchor_candidates:
        return {
            "status": "unavailable",
            "reason": missing_reason,
            "period": {
                "kind": period,
                "requested_as_of_month": as_of_month,
                "calendar_start": calendar_start.isoformat(),
                "end_date": end_date.isoformat(),
            },
            "amounts": None,
        }
    anchor_date, anchor_row = anchor_candidates[-1]

    # Sum completed cash_flows in [calendar_start, end_date] strictly read-only in 80-digit Decimal.
    raw_flows = tuple(storage.get_raw_cash_flows(account=account_id))
    derivation = derive_cash_flow_dataset_rows(raw_flows, account=account_id)
    completed_by_id = {facts.record_id: facts for facts in derivation.completed_rows}
    op_store_ro: Optional[Any] = None
    op_store_loaded = False

    with localcontext() as ctx:
        ctx.prec = 80
        flow_sum = Decimal("0")
        incomplete_flow_ids: list[str] = []
        for raw in raw_flows:
            completed = completed_by_id.get(raw.record_id) if raw.record_id else None
            if completed is None:
                parsed_flow_date = parse_cash_flow_date(raw.raw_fields.get("flow_date"))
                # Fail closed if an incomplete/malformed row falls inside the period OR has an unparseable date.
                if parsed_flow_date is None or calendar_start <= parsed_flow_date <= end_date:
                    incomplete_flow_ids.append(raw.record_id or "(missing_record_id)")
                continue
            if not (calendar_start <= completed.flow_date <= end_date):
                continue
            if completed.currency != "CNY":
                if not op_store_loaded:
                    op_store_ro = _open_operation_store_readonly(operation_state_store)
                    op_store_loaded = True
                fp = cash_flow_generated_fingerprint(completed)
                row_dict = {
                    "record_id": completed.record_id,
                    "flow_date": completed.flow_date.isoformat(),
                    "exchange_rate": canonical_holding_number(completed.exchange_rate),
                    "cny_amount": canonical_holding_number(completed.cny_amount),
                    "generated_fingerprint": fp,
                }
                confirmation = (
                    op_store_ro.latest_fx_confirmation(completed.record_id)
                    if op_store_ro is not None
                    else None
                )
                evaluation = evaluate_cash_flow_fx_confirmation(row_dict, confirmation)
                if not evaluation.get("valid"):
                    incomplete_flow_ids.append(completed.record_id)
                    continue
            flow_sum += completed.cny_amount
        if incomplete_flow_ids:
            return {
                "status": "unavailable",
                "reason": "incomplete_cash_flows_in_period",
                "period": {
                    "kind": period,
                    "requested_as_of_month": as_of_month,
                    "calendar_start": calendar_start.isoformat(),
                    "anchor_date": anchor_date.isoformat(),
                    "end_date": end_date.isoformat(),
                },
                "amounts": None,
                "incomplete_record_ids": sorted(set(incomplete_flow_ids)),
            }
        opening_assets = Decimal(str(anchor_row["total_value"])).quantize(
            CASH_FLOW_MONEY_QUANT,
            rounding=ROUND_HALF_UP,
        )
        ending_assets = Decimal(str(end_row["total_value"])).quantize(
            CASH_FLOW_MONEY_QUANT,
            rounding=ROUND_HALF_UP,
        )
        external_cf = flow_sum.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP)
        period_pnl = (ending_assets - opening_assets - external_cf).quantize(
            CASH_FLOW_MONEY_QUANT,
            rounding=ROUND_HALF_UP,
        )

    return {
        "status": "ok",
        "period": {
            "kind": period,
            "requested_as_of_month": as_of_month,
            "calendar_start": calendar_start.isoformat(),
            "anchor_date": anchor_date.isoformat(),
            "end_date": end_date.isoformat(),
            "timezone": "Asia/Shanghai",
        },
        "amounts": {
            "currency": "CNY",
            "opening_assets": canonical_holding_number(opening_assets),
            "external_cash_flow": canonical_holding_number(external_cf),
            "period_pnl": canonical_holding_number(period_pnl),
            "ending_assets": canonical_holding_number(ending_assets),
        },
    }


def _track_stale_flag(status: Optional[str]) -> Optional[bool]:
    """Project a dual-track freshness status onto a tri-state stale flag."""
    if status == "stale":
        return True
    if status == "ok":
        return False
    return None


def _lossless_number_str(value: Any) -> Optional[str]:
    """Convert a finite numeric/Decimal/string financial value into canonical decimal text."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return canonical_holding_number(value) if value.is_finite() else None
    if isinstance(value, (int, float)):
        parsed = Decimal(str(value))
        return canonical_holding_number(parsed) if parsed.is_finite() else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = Decimal(text)
        except (InvalidOperation, ValueError):
            return text
        return canonical_holding_number(parsed) if parsed.is_finite() else None
    return str(value)


def _snapshot_sqlite_futu_decimal_rows(storage: Any, account_id: str, broker: str = "富途") -> dict[str, dict[str, Any]]:
    """Read exact SQLite DECIMAL TEXT rows for Futu holdings (empty when non-SQLite)."""
    if getattr(storage, "backend_name", None) != "sqlite":
        return {}
    holdings_repo = getattr(storage, "holdings", None)
    if holdings_repo is None or not hasattr(holdings_repo, "list_holding_decimal_rows"):
        return {}
    rows = holdings_repo.list_holding_decimal_rows(account=account_id, broker=broker)
    return {
        str(row["asset_id"]): row
        for row in rows
        if row.get("asset_id")
    }


def _convert_floats_lossless(value: Any) -> Any:
    """Recursively convert float/Decimal financial values into canonical decimal text."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (Decimal, float)):
        return _lossless_number_str(value)
    if isinstance(value, Mapping):
        return {str(k): _convert_floats_lossless(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_convert_floats_lossless(item) for item in value]
    return value


def _lossless_balance_sync_item(
    item: Mapping[str, Any],
    *,
    before_rows: Mapping[str, Mapping[str, Any]],
    after_rows: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    out = dict(item)
    asset_id = str(out.get("asset_id") or "")
    before_row = before_rows.get(asset_id)
    after_row = after_rows.get(asset_id)
    current_str = (
        _lossless_number_str(before_row["quantity"])
        if before_row is not None and before_row.get("quantity") not in (None, "")
        else _lossless_number_str(out.get("current"))
    )
    target_str = (
        _lossless_number_str(after_row["quantity"])
        if after_row is not None and after_row.get("quantity") not in (None, "")
        else _lossless_number_str(out.get("target"))
    )
    if current_str is not None and target_str is not None:
        with localcontext() as ctx:
            ctx.prec = 80
            delta_str = canonical_holding_number(Decimal(target_str) - Decimal(current_str))
    else:
        delta_str = _lossless_number_str(out.get("delta"))
    out["current"] = current_str
    out["target"] = target_str
    out["delta"] = delta_str
    if isinstance(out.get("projected_fields"), Mapping):
        pf = dict(out["projected_fields"])
        for num_field in ("quantity", "avg_cost"):
            if num_field in pf and pf[num_field] is not None:
                pf[num_field] = _lossless_number_str(pf[num_field])
        out["projected_fields"] = pf
    if isinstance(out.get("field_updates"), Mapping):
        fu = dict(out["field_updates"])
        for num_field in ("quantity", "avg_cost"):
            if num_field in fu and fu[num_field] is not None:
                fu[num_field] = _lossless_number_str(fu[num_field])
        out["field_updates"] = fu
    return out


def _lossless_futu_source_metadata(meta: Any) -> Any:
    if not isinstance(meta, Mapping):
        return meta
    out = dict(meta)
    pending = out.get("pending_asset")
    if isinstance(pending, Mapping):
        pending_copy = dict(pending)
        if pending_copy.get("amount") is not None:
            pending_copy["amount"] = _lossless_number_str(pending_copy["amount"])
        out["pending_asset"] = pending_copy
    account_assets = out.get("account_assets")
    if isinstance(account_assets, Mapping):
        out["account_assets"] = _convert_floats_lossless(account_assets)
    return out


def _parse_optional_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _lossless_futu_sync_payload(
    result: Mapping[str, Any],
    *,
    before_rows: Mapping[str, Mapping[str, Any]],
    after_rows: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Build a lossless Decimal-text Lynx response for futu-sync without altering OM outputs."""
    out = dict(result)
    if isinstance(out.get("source_metadata"), Mapping):
        out["source_metadata"] = _lossless_futu_source_metadata(out["source_metadata"])

    precision_conflicts: list[dict[str, Any]] = []
    raw_positions = out.get("positions")
    if isinstance(raw_positions, list):
        positions_out: list[dict[str, Any]] = []
        for pos in raw_positions:
            if not isinstance(pos, Mapping):
                positions_out.append(pos)
                continue
            pos_copy = dict(pos)
            asset_id = str(pos_copy.get("asset_id") or "")
            before_row = before_rows.get(asset_id)
            after_row = after_rows.get(asset_id)
            action = str(pos_copy.get("action") or "")

            if before_row is not None and before_row.get("quantity") not in (None, ""):
                current_qty_dec = _parse_optional_decimal(before_row["quantity"])
            else:
                current_qty_dec = _parse_optional_decimal(pos_copy.get("current_quantity"))

            if before_row is not None:
                current_cost_dec = (
                    _parse_optional_decimal(before_row["avg_cost"])
                    if before_row.get("avg_cost") not in (None, "")
                    else None
                )
            else:
                current_cost_dec = _parse_optional_decimal(pos_copy.get("current_avg_cost"))

            if (
                after_row is not None
                and action in {"create", "update", "zero"}
                and after_row.get("quantity") not in (None, "")
            ):
                target_qty_dec = _parse_optional_decimal(after_row["quantity"])
            else:
                target_qty_dec = _parse_optional_decimal(pos_copy.get("target_quantity"))

            if after_row is not None and action in {"create", "update", "zero"}:
                target_cost_dec = (
                    _parse_optional_decimal(after_row["avg_cost"])
                    if after_row.get("avg_cost") not in (None, "")
                    else None
                )
            else:
                target_cost_dec = _parse_optional_decimal(pos_copy.get("target_avg_cost"))

            pos_copy["current_quantity"] = (
                canonical_holding_number(current_qty_dec)
                if current_qty_dec is not None
                else _lossless_number_str(pos_copy.get("current_quantity"))
            )
            pos_copy["current_avg_cost"] = (
                canonical_holding_number(current_cost_dec)
                if current_cost_dec is not None
                else None
            )
            pos_copy["target_quantity"] = (
                canonical_holding_number(target_qty_dec)
                if target_qty_dec is not None
                else _lossless_number_str(pos_copy.get("target_quantity"))
            )
            pos_copy["target_avg_cost"] = (
                canonical_holding_number(target_cost_dec)
                if target_cost_dec is not None
                else None
            )

            if current_qty_dec is not None and target_qty_dec is not None:
                qty_changed = current_qty_dec != target_qty_dec
                pos_copy["quantity_changed"] = qty_changed
            else:
                qty_changed = bool(pos_copy.get("quantity_changed"))
            cost_changed = current_cost_dec != target_cost_dec
            pos_copy["cost_changed"] = cost_changed

            if action == "unchanged" and (qty_changed or cost_changed):
                action = "zero" if target_qty_dec == Decimal("0") else "update"
                pos_copy["action"] = action

            conflict_fields: list[str] = []
            if action != "unchanged" and before_row is not None:
                if (
                    current_qty_dec is not None
                    and target_qty_dec is not None
                    and current_qty_dec != target_qty_dec
                    and _is_float_lossy(current_qty_dec)
                    and float(current_qty_dec) == float(target_qty_dec)
                ):
                    conflict_fields.append("quantity")
                if (
                    current_cost_dec is not None
                    and target_cost_dec is not None
                    and current_cost_dec != target_cost_dec
                    and _is_avg_cost_projection_lossy(current_cost_dec)
                ):
                    with localcontext() as ctx:
                        ctx.prec = 80
                        compat_avg = float(
                            current_cost_dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        )
                    if compat_avg == float(target_cost_dec):
                        conflict_fields.append("avg_cost")

            pos_copy["precision_conflict"] = bool(conflict_fields)
            if conflict_fields:
                reason = (
                    f"refusing lossy float overwrite of high-precision "
                    f"{', '.join(conflict_fields)} for {asset_id}; "
                    "pass exact Decimal/text or preserve SQLite exact state"
                )
                pos_copy["conflict_fields"] = conflict_fields
                pos_copy["conflict_code"] = "LOSSY_PRECISION_OVERWRITE"
                pos_copy["conflict_reason"] = reason
                precision_conflicts.append({
                    "asset_id": asset_id,
                    "fields": list(conflict_fields),
                    "code": "LOSSY_PRECISION_OVERWRITE",
                    "message": reason,
                })
            positions_out.append(pos_copy)
        out["positions"] = positions_out
        if isinstance(out.get("summary"), Mapping):
            summary_out = dict(out["summary"])
            summary_out.update({
                "created": sum(
                    p.get("action") == "create" for p in positions_out if isinstance(p, Mapping)
                ),
                "updated": sum(
                    p.get("action") == "update" for p in positions_out if isinstance(p, Mapping)
                ),
                "zeroed": sum(
                    p.get("action") == "zero" for p in positions_out if isinstance(p, Mapping)
                ),
                "unchanged": sum(
                    p.get("action") == "unchanged" for p in positions_out if isinstance(p, Mapping)
                ),
                "quantity_changed": sum(
                    bool(p.get("quantity_changed")) for p in positions_out if isinstance(p, Mapping)
                ),
                "cost_changed": sum(
                    bool(p.get("cost_changed")) for p in positions_out if isinstance(p, Mapping)
                ),
                "precision_conflicts": len(precision_conflicts),
            })
            out["summary"] = summary_out

    raw_cash_mmf = out.get("cash_mmf")
    if isinstance(raw_cash_mmf, Mapping):
        cash_mmf = dict(raw_cash_mmf)
        if isinstance(cash_mmf.get("source_metadata"), Mapping):
            cash_mmf["source_metadata"] = _lossless_futu_source_metadata(cash_mmf["source_metadata"])
        if isinstance(cash_mmf.get("cash_observations"), Mapping):
            cash_mmf["cash_observations"] = {
                str(cur): _lossless_number_str(val)
                for cur, val in cash_mmf["cash_observations"].items()
            }
        if isinstance(cash_mmf.get("items"), list):
            cash_mmf["items"] = [
                _lossless_balance_sync_item(item, before_rows=before_rows, after_rows=after_rows)
                if isinstance(item, Mapping)
                else item
                for item in cash_mmf["items"]
            ]
        if isinstance(cash_mmf.get("cash_write"), Mapping):
            cash_mmf["cash_write"] = _lossless_balance_sync_item(
                cash_mmf["cash_write"],
                before_rows=before_rows,
                after_rows=after_rows,
            )
        out["cash_mmf"] = cash_mmf

    if isinstance(out.get("reconciliation"), Mapping):
        out["reconciliation"] = _convert_floats_lossless(out["reconciliation"])

    out["precision_conflicts"] = precision_conflicts
    out["can_confirm"] = len(precision_conflicts) == 0
    out["precision_boundary"] = {
        "upstream_broker_source": "futu_opend_float64",
        "local_ledger_source": "sqlite_decimal_text",
    }
    return out


# ========== Router Definition ==========


router = APIRouter(prefix=LYNX_API_PREFIX)


# ----- Category 1: Read-Only Query Routes (scope="read", zero writes) -----


@router.get(
    "/health",
    tags=["lynx-system"],
    response_model=LynxHealthResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_health(
    request: Request,
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    def _run():
        svc = _service(request)
        backend = str(getattr(svc.storage, "backend_name", "unknown"))
        coordinator = getattr(request.app.state, "backup_quiesce", None)
        quiescing = bool(coordinator.is_quiescing()) if coordinator is not None else False
        return {
            "success": True,
            "status": "ok",
            "service": "portfolio-management",
            "api_version": PM_LYNX_API_VERSION,
            "storage_backend": backend,
            "quiescing": quiescing,
            "retrieved_at_utc": _now_utc_iso(),
        }

    return _call_lynx(_run)


@router.get(
    "/accounts",
    tags=["lynx-accounts"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_list_accounts(
    request: Request,
    include_archived: bool = Query(True),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    return _call_lynx(
        lambda: _service(request).account_group_service().list_accounts(
            include_archived=include_archived
        )
    )


@router.get(
    "/groups",
    tags=["lynx-groups"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_list_groups(
    request: Request,
    include_archived: bool = Query(False),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    return _call_lynx(
        lambda: _service(request).account_group_service().list_groups(
            include_archived=include_archived
        )
    )


@router.get(
    "/groups/{group_id}/overview",
    tags=["lynx-groups"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_group_overview(
    request: Request,
    group_id: Annotated[str, Path(min_length=1, max_length=64)],
    price_timeout: int = Query(30, ge=1, le=300),
    include_cash: bool = Query(True),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    return _call_lynx(
        lambda: _service(request).account_group_service().get_group_overview(
            group_id,
            price_timeout=price_timeout,
            include_cash=include_cash,
        )
    )


@router.post(
    "/groups/adhoc/overview",
    tags=["lynx-groups"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Read-only lossless 80-digit aggregation for an ad-hoc list of accounts. Requires read scope.",
)
def lynx_adhoc_group_overview(
    request: Request,
    payload: AdhocGroupOverviewRequest,
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    return _call_lynx(
        lambda: _service(request).account_group_service().get_adhoc_group_overview(
            payload.account_ids,
            price_timeout=payload.price_timeout,
            include_cash=payload.include_cash,
        )
    )


@router.get(
    "/accounts/{account_id}/overview",
    tags=["lynx-accounts"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_account_overview(
    request: Request,
    account_id: Annotated[str, Path(min_length=1, max_length=64)],
    price_timeout: int = Query(30, ge=1, le=300),
    include_cash: bool = Query(True),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    def _run():
        svc = _service(request)
        group_svc = svc.account_group_service()
        account_info = group_svc.get_account(account_id)["account"]
        dist = group_svc.get_account_distribution(
            account_id,
            price_timeout=price_timeout,
            include_cash=include_cash,
        )
        nav_rows = _read_nav_rows_lossless(svc.storage, account_id)
        latest_nav = nav_rows[-1] if nav_rows else None
        returns = _compute_independent_account_returns(
            nav_rows,
            start_year=account_info.get("start_year"),
        )
        sync_report = svc.sync_status_service().get_status(accounts=[account_id])
        account_sync = (sync_report.get("accounts") or [None])[0]
        sync_gaps = list((account_sync or {}).get("gaps") or ())
        blocker_count = sum(1 for gap in sync_gaps if gap.get("severity") == "blocker")
        futu_sync_status = (account_sync or {}).get("futu_sync_status")
        manual_snapshot_status = (account_sync or {}).get("manual_snapshot_status")
        return {
            "success": True,
            "account_id": account_id,
            "account": account_info,
            "valuation": {
                "priced_total_value_cny": dist["priced_total_value_cny"],
                "total_value_cny": dist["total_value_cny"],
                "valuation_completeness": dist["valuation_completeness"],
                "by_type": dist["by_type"],
            },
            "latest_nav": latest_nav,
            "returns": returns,
            "freshness": {
                "online_sync_at_utc": (account_sync or {}).get("online_sync_at_utc"),
                "manual_snapshot_at_utc": (account_sync or {}).get("manual_snapshot_at_utc"),
                "futu_sync_status": futu_sync_status,
                "futu_sync_age_hours": (account_sync or {}).get("futu_sync_age_hours"),
                "manual_snapshot_status": manual_snapshot_status,
                "manual_snapshot_age_days": (account_sync or {}).get("manual_snapshot_age_days"),
                "valuation_freshness": (account_sync or {}).get("valuation_freshness"),
                "online_sync_stale": _track_stale_flag(futu_sync_status),
                "manual_snapshot_stale": _track_stale_flag(manual_snapshot_status),
            },
            "gaps": sync_gaps,
            "blocker_count": blocker_count,
            "retrieved_at_utc": _now_utc_iso(),
        }

    return _call_lynx(_run)


@router.get(
    "/accounts/{account_id}/nav",
    tags=["lynx-nav"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_account_nav(
    request: Request,
    account_id: Annotated[str, Path(min_length=1, max_length=64)],
    days: int = Query(30, ge=1, le=10000),
    as_of_month: Optional[str] = Query(None, pattern=_MONTH_PATTERN),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    def _run():
        svc = _service(request)
        account_info = svc.account_group_service().get_account(account_id)["account"]
        all_rows = _read_nav_rows_lossless(svc.storage, account_id)
        today = bj_today()
        cutoff = today - timedelta(days=days)
        history = [
            row
            for row in all_rows
            if row.get("date") and date.fromisoformat(row["date"]) >= cutoff
        ]
        latest = all_rows[-1] if all_rows else None
        resolved_month = (
            as_of_month
            or (latest["date"][:7] if latest and latest.get("date") else today.strftime("%Y-%m"))
        )
        op_store = getattr(svc, "_operation_state_store", None)
        capital_facts = {
            "as_of_month": resolved_month,
            "mtd": _compute_lossless_capital_facts_period(
                storage=svc.storage,
                account_id=account_id,
                nav_rows=all_rows,
                period="mtd",
                as_of_month=resolved_month,
                today=today,
                operation_state_store=op_store,
            ),
            "ytd": _compute_lossless_capital_facts_period(
                storage=svc.storage,
                account_id=account_id,
                nav_rows=all_rows,
                period="ytd",
                as_of_month=resolved_month,
                today=today,
                operation_state_store=op_store,
            ),
        }
        return {
            "success": True,
            "account_id": account_id,
            "start_year": account_info.get("start_year"),
            "days": days,
            "latest": latest,
            "history": history,
            "count": len(history),
            "capital_facts": capital_facts,
        }

    return _call_lynx(_run)


@router.get(
    "/accounts/{account_id}/distribution",
    tags=["lynx-accounts"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_account_distribution(
    request: Request,
    account_id: Annotated[str, Path(min_length=1, max_length=64)],
    price_timeout: int = Query(30, ge=1, le=300),
    include_cash: bool = Query(True),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    return _call_lynx(
        lambda: _service(request).account_group_service().get_account_distribution(
            account_id,
            price_timeout=price_timeout,
            include_cash=include_cash,
        )
    )


@router.get(
    "/accounts/{account_id}/holdings",
    tags=["lynx-holdings"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_account_holdings(
    request: Request,
    account_id: Annotated[str, Path(min_length=1, max_length=64)],
    include_zero: bool = Query(False),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    return _call_lynx(
        lambda: _service(request).manual_holding_service().list_account_holdings(
            account_id,
            include_zero=include_zero,
        )
    )


@router.get(
    "/cash-flows",
    tags=["lynx-cash-flows"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_list_cash_flows(
    request: Request,
    account: Optional[str] = Query(None, min_length=1, max_length=64),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    return _call_lynx(
        lambda: _service(request).cash_flow_api_service().list_cash_flows(account=account)
    )


@router.get(
    "/cash-flows/effects",
    tags=["lynx-cash-flows"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_list_cash_flow_effects(
    request: Request,
    account: Optional[str] = Query(None, min_length=1, max_length=64),
    latest_only: bool = Query(True),
    states: Optional[str] = Query(None, description="Comma-separated effect states filter."),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    def _run():
        parsed_states: Optional[set[str]] = None
        if states is not None and states.strip():
            parts = {part.strip() for part in states.split(",") if part.strip()}
            invalid = sorted(parts - KNOWN_STATES)
            if invalid:
                raise ValueError(f"unsupported effect states: {invalid}")
            parsed_states = parts
        db_path = CashFlowEffectStore.resolve_db_path()
        if not db_path.exists():
            return {
                "success": True,
                "account": account,
                "effects": [],
                "count": 0,
                "effects_store_initialized": False,
            }
        ro_store = CashFlowEffectStore(db_path=db_path, read_only=True)
        effects = ro_store.list_effects(
            account=account,
            latest_only=latest_only,
            states=parsed_states,
        )
        return {
            "success": True,
            "account": account,
            "effects": effects,
            "count": len(effects),
            "effects_store_initialized": True,
        }

    return _call_lynx(_run)


@router.get(
    "/status/sync-and-gaps",
    tags=["lynx-status"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_sync_and_gaps(
    request: Request,
    accounts: Optional[str] = Query(None, description="Comma-separated account IDs."),
    run_date: Optional[str] = Query(None, pattern=_DATE_PATTERN),
    _principal: LynxPrincipal = Depends(require_lynx_scope("read")),
):
    def _run():
        parsed_accounts = (
            [item.strip() for item in accounts.split(",") if item.strip()]
            if accounts is not None and accounts.strip()
            else None
        )
        parsed_run_date = date.fromisoformat(run_date) if run_date else None
        return _service(request).get_sync_and_gaps(
            accounts=parsed_accounts,
            run_date=parsed_run_date,
        )

    return _call_lynx(_run)


# ----- Category 2: Regular Financial Fact Write Routes (scope="write", dry_run=True default) -----


@router.post(
    "/accounts/{account_id}/holdings",
    tags=["lynx-holdings"],
    response_model=LynxBaseResponse,
    responses=LYNX_HOLDING_CREATE_RESPONSES,
    description="Create a non-direct manual holding. Defaults to dry_run=true, confirm=false (zero writes).",
)
def lynx_create_holding(
    request: Request,
    account_id: Annotated[str, Path(min_length=1, max_length=64)],
    payload: CreateHoldingRequest,
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    def _run():
        result = _service(request).manual_holding_service().create_holding(
            account_id=account_id,
            broker=payload.broker,
            asset_id=payload.asset_id,
            asset_name=payload.asset_name,
            asset_type=payload.asset_type,
            quantity=payload.quantity,
            currency=payload.currency,
            avg_cost=payload.avg_cost,
            contract_multiplier=payload.contract_multiplier,
            asset_class=payload.asset_class,
            industry=payload.industry,
            tag=payload.tag,
            snapshot_as_of=payload.snapshot_as_of,
            dry_run=payload.dry_run,
            confirm=payload.confirm,
            actor=principal.actor,
            reason=payload.reason,
        )
        envelope = result if result.get("success") is True else {"success": True, **result}
        return _lynx_json(envelope, status_code=200 if result.get("dry_run") else 201)

    return _call_lynx(_run)


@router.patch(
    "/holdings/{record_id}",
    tags=["lynx-holdings"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Update a non-direct manual holding with optimistic row_version lock. Defaults to dry_run=true, confirm=false.",
)
def lynx_patch_holding(
    request: Request,
    record_id: Annotated[str, Path(min_length=1, max_length=128, pattern=_RECORD_ID_PATTERN)],
    payload: PatchHoldingRequest,
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    def _run():
        fields_set = payload.model_fields_set
        kwargs: dict[str, Any] = {
            "expected_row_version": payload.expected_row_version,
            "dry_run": payload.dry_run,
            "confirm": payload.confirm,
            "actor": principal.actor,
            "reason": payload.reason,
        }
        for field_name in (
            "quantity",
            "avg_cost",
            "contract_multiplier",
            "asset_name",
            "asset_type",
            "broker",
            "currency",
            "asset_class",
            "industry",
            "tag",
            "snapshot_as_of",
        ):
            if field_name in fields_set:
                kwargs[field_name] = getattr(payload, field_name)
        return _service(request).manual_holding_service().update_holding(record_id, **kwargs)

    return _call_lynx(_run)


@router.post(
    "/accounts/{account_id}/holdings/batch-snapshot",
    tags=["lynx-holdings"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Atomic non-direct broker batch snapshot preview -> confirm. Defaults to dry_run=true, confirm=false.",
)
def lynx_batch_snapshot(
    request: Request,
    account_id: Annotated[str, Path(min_length=1, max_length=64)],
    payload: BatchSnapshotRequest,
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    return _call_lynx(
        lambda: _service(request).manual_holding_service().batch_snapshot(
            account_id=account_id,
            broker=payload.broker,
            items=[item.model_dump() for item in payload.items],
            snapshot_as_of=payload.snapshot_as_of,
            zero_missing_in_broker=payload.zero_missing_in_broker,
            dry_run=payload.dry_run,
            confirm=payload.confirm,
            preview_hash=payload.preview_hash,
            actor=principal.actor,
            reason=payload.reason,
        )
    )


@router.post(
    "/cash-flows",
    tags=["lynx-cash-flows"],
    response_model=LynxBaseResponse,
    responses=LYNX_CASH_FLOW_CREATE_RESPONSES,
    description="Create external cash flow (supports canonical '富途' for managed accounts). Defaults to dry_run=true, confirm=false.",
)
def lynx_create_cash_flow(
    request: Request,
    payload: CreateCashFlowRequest,
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    return _call_lynx(
        lambda: _service(request).cash_flow_api_service().create_cash_flow(
            account=payload.account,
            broker=payload.broker,
            flow_date=payload.flow_date,
            amount=payload.amount,
            currency=payload.currency,
            remark=payload.remark,
            exchange_rate=payload.exchange_rate,
            rate_date=payload.rate_date,
            rate_source=payload.rate_source,
            exchange_rate_evidence_type=payload.exchange_rate_evidence_type,
            client_request_id=payload.client_request_id,
            dry_run=payload.dry_run,
            confirm=payload.confirm,
            actor=principal.actor,
        )
    )


@router.post(
    "/cash-flows/{record_id}/fx-confirm",
    tags=["lynx-cash-flows"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Explicit FX confirmation for foreign cash-flow rows. Defaults to dry_run=true, confirm=false.",
)
def lynx_confirm_cash_flow_fx(
    request: Request,
    record_id: Annotated[str, Path(min_length=1, max_length=128, pattern=_RECORD_ID_PATTERN)],
    payload: FxConfirmRequest,
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    return _call_lynx(
        lambda: _service(request).cash_flow_api_service().confirm_fx(
            record_id,
            exchange_rate=payload.exchange_rate,
            rate_date=payload.rate_date,
            rate_source=payload.rate_source,
            exchange_rate_evidence_type=payload.exchange_rate_evidence_type,
            dry_run=payload.dry_run,
            confirm=payload.confirm,
            actor=principal.actor,
        )
    )


@router.post(
    "/cash-flows/effects/{effect_id}/recover",
    tags=["lynx-cash-flows"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Deterministic SQLite receipt recovery for applying cash_flow effects. Defaults to dry_run=true, confirm=false.",
)
def lynx_recover_cash_flow_effect(
    request: Request,
    effect_id: Annotated[str, Path(min_length=1, max_length=128, pattern=_RECORD_ID_PATTERN)],
    payload: RecoverEffectRequest = Body(default_factory=RecoverEffectRequest),
    _principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    return _call_lynx(
        lambda: _service(request).cash_flow_api_service().recover_effect(
            effect_id,
            dry_run=payload.dry_run,
            confirm=payload.confirm,
        )
    )


@router.post(
    "/accounts/{account_id}/futu-sync",
    tags=["lynx-accounts"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Controlled single-account Futu holdings sync. Defaults to dry_run=true, confirm=false.",
)
def lynx_account_futu_sync(
    request: Request,
    account_id: Annotated[str, Path(min_length=1, max_length=64)],
    payload: AccountFutuSyncRequest = Body(default_factory=AccountFutuSyncRequest),
    _principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    def _run():
        if not payload.dry_run and not payload.confirm:
            raise ManualHoldingError(
                "futu-sync with dry_run=False requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )
        if payload.allow_empty_stock_snapshot and not payload.confirm:
            raise ManualHoldingError(
                "allow_empty_stock_snapshot=True requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )
        svc = _service(request)
        if getattr(svc.storage, "backend_name", None) == "sqlite" and hasattr(svc.storage, "accounts"):
            acc = svc.storage.accounts.get_account(account_id)
            if acc is None:
                raise AccountGroupError(
                    f"account not found: {account_id}",
                    code="ACCOUNT_NOT_FOUND",
                    status_code=404,
                    details={"account_id": account_id},
                )
            if acc["status"] == "archived":
                raise AccountGroupError(
                    f"archived account cannot run futu-sync: {account_id}",
                    code="ACCOUNT_ARCHIVED",
                    status_code=409,
                    details={"account_id": account_id},
                )
        before_rows = _snapshot_sqlite_futu_decimal_rows(svc.storage, account_id)
        result = svc.sync_futu_holdings(
            account=account_id,
            dry_run=payload.dry_run,
            confirm=payload.confirm,
            allow_empty_stock_snapshot=payload.allow_empty_stock_snapshot,
        )
        if isinstance(result, Mapping) and result.get("success") is not False:
            after_rows = (
                _snapshot_sqlite_futu_decimal_rows(svc.storage, account_id)
                if not payload.dry_run
                else {}
            )
            return _lossless_futu_sync_payload(
                result,
                before_rows=before_rows,
                after_rows=after_rows,
            )
        if isinstance(result, Mapping) and result.get("success") is False:
            error_text = str(result.get("error") or result.get("message") or "futu-sync failed")
            lowered_error = error_text.lower()
            if (
                result.get("conflict") is True
                or "lossy float overwrite" in lowered_error
                or "holding mutation conflict" in lowered_error
            ):
                lossless_failure = _lossless_futu_sync_payload(
                    result,
                    before_rows=before_rows,
                    after_rows={},
                )
                conflict_code = str(
                    result.get("conflict_code")
                    or (
                        "LOSSY_PRECISION_OVERWRITE"
                        if "lossy float overwrite" in lowered_error
                        else "HOLDING_MUTATION_CONFLICT"
                    )
                )
                return build_lynx_error_response(
                    status_code=409,
                    error_code=conflict_code,
                    message=error_text,
                    details={
                        "account_id": account_id,
                        "write_stage": result.get("write_stage"),
                        "partial_write_possible": bool(
                            result.get("partial_write_possible", False)
                        ),
                        "precision_conflicts": lossless_failure.get("precision_conflicts", []),
                        "positions": lossless_failure.get("positions", []),
                    },
                )
        return result

    return _call_lynx(_run)


# ----- Category 3: Technical Workflow & Dedicated Confirm Routes (scope="write") -----


@router.post(
    "/cash-flows/{record_id}/discover",
    tags=["lynx-cash-flows"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Minimal technical write: scan cash_flow_effects.sqlite3 only; zero writes to portfolio.sqlite3.",
)
def lynx_discover_cash_flow(
    request: Request,
    record_id: Annotated[str, Path(min_length=1, max_length=128, pattern=_RECORD_ID_PATTERN)],
    _principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    return _call_lynx(
        lambda: _service(request).cash_flow_api_service().discover_cash_flow(record_id)
    )


@router.post(
    "/cash-flows/effects/{effect_id}/preview",
    tags=["lynx-cash-flows"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Minimal technical write: preview effect and issue preview_hash in cash_flow_effects.sqlite3 only.",
)
def lynx_preview_cash_flow_effect(
    request: Request,
    effect_id: Annotated[str, Path(min_length=1, max_length=128, pattern=_RECORD_ID_PATTERN)],
    payload: PreviewEffectRequest = Body(default_factory=PreviewEffectRequest),
    _principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    return _call_lynx(
        lambda: _service(request).cash_flow_api_service().preview_effect(
            effect_id,
            external_action=payload.external_action,
            historical_apply=payload.historical_apply,
            futu_posting=(
                payload.futu_posting.model_dump()
                if payload.futu_posting is not None
                else None
            ),
        )
    )


@router.post(
    "/cash-flows/effects/{effect_id}/confirm",
    tags=["lynx-cash-flows"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Dedicated effect confirmation route requiring confirm=true and matching preview_hash.",
)
def lynx_confirm_cash_flow_effect(
    request: Request,
    effect_id: Annotated[str, Path(min_length=1, max_length=128, pattern=_RECORD_ID_PATTERN)],
    payload: ConfirmEffectRequest,
    _principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    return _call_lynx(
        lambda: _service(request).cash_flow_api_service().confirm_effect(
            effect_id,
            preview_hash=payload.preview_hash,
            confirm=payload.confirm,
            external_action=payload.external_action,
            historical_apply=payload.historical_apply,
            run_id=payload.run_id,
            futu_posting=(
                payload.futu_posting.model_dump()
                if payload.futu_posting is not None
                else None
            ),
        )
    )


# ----- Category 4: Non-Financial Metadata Routes (scope="write") -----


@router.post(
    "/accounts",
    tags=["lynx-accounts"],
    status_code=201,
    response_model=LynxBaseResponse,
    responses=LYNX_CREATED_201_RESPONSES,
)
def lynx_create_account(
    request: Request,
    payload: CreateAccountRequest,
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    return _call_lynx(
        lambda: _service(request).account_group_service().create_account(
            account_id=payload.account_id,
            display_name=payload.display_name,
            account_kind=payload.account_kind,
            base_currency=payload.base_currency,
            sync_mode=payload.sync_mode,
            nav_enabled=payload.nav_enabled,
            start_year=payload.start_year,
            notes=payload.notes,
            actor=principal.actor,
            reason=payload.reason,
        ),
        default_status=201,
    )


@router.patch(
    "/accounts/{account_id}",
    tags=["lynx-accounts"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_patch_account(
    request: Request,
    account_id: Annotated[str, Path(min_length=1, max_length=64)],
    payload: PatchAccountRequest,
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    def _run():
        fields_set = payload.model_fields_set
        kwargs: dict[str, Any] = {
            "confirm": payload.confirm,
            "actor": principal.actor,
            "reason": payload.reason,
        }
        for field_name in (
            "display_name",
            "account_kind",
            "base_currency",
            "sync_mode",
            "nav_enabled",
            "start_year",
            "status",
            "notes",
        ):
            if field_name in fields_set:
                kwargs[field_name] = getattr(payload, field_name)
        return _service(request).account_group_service().update_account(account_id, **kwargs)

    return _call_lynx(_run)


@router.post(
    "/groups",
    tags=["lynx-groups"],
    status_code=201,
    response_model=LynxBaseResponse,
    responses=LYNX_CREATED_201_RESPONSES,
)
def lynx_create_group(
    request: Request,
    payload: CreateGroupRequest,
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    return _call_lynx(
        lambda: _service(request).account_group_service().create_group(
            name=payload.name,
            account_ids=payload.account_ids,
            group_id=payload.group_id,
            description=payload.description,
            display_order=payload.display_order,
            actor=principal.actor,
            reason=payload.reason,
        ),
        default_status=201,
    )


@router.patch(
    "/groups/{group_id}",
    tags=["lynx-groups"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
)
def lynx_patch_group(
    request: Request,
    group_id: Annotated[str, Path(min_length=1, max_length=64)],
    payload: PatchGroupRequest,
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    def _run():
        fields_set = payload.model_fields_set
        kwargs: dict[str, Any] = {
            "actor": principal.actor,
            "reason": payload.reason,
        }
        for field_name in ("name", "description", "display_order", "archived", "account_ids"):
            if field_name in fields_set:
                kwargs[field_name] = getattr(payload, field_name)
        return _service(request).account_group_service().update_group(group_id, **kwargs)

    return _call_lynx(_run)


@router.delete(
    "/groups/{group_id}",
    tags=["lynx-groups"],
    response_model=LynxBaseResponse,
    responses=LYNX_ERROR_RESPONSES,
    description="Delete ONLY the group mapping (never deletes accounts or holdings). Requires confirm=true.",
)
def lynx_delete_group(
    request: Request,
    group_id: Annotated[str, Path(min_length=1, max_length=64)],
    confirm: bool = Query(False),
    payload: Optional[DeleteGroupRequest] = Body(default=None),
    principal: LynxPrincipal = Depends(require_lynx_scope("write")),
):
    effective_confirm = bool(confirm or (payload.confirm if payload is not None else False))
    effective_reason = payload.reason if payload is not None else None
    return _call_lynx(
        lambda: _service(request).account_group_service().delete_group(
            group_id,
            confirm=effective_confirm,
            actor=principal.actor,
            reason=effective_reason,
        )
    )
