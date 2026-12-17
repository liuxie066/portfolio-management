"""Shared NFKC broker identity normalization and per-operation authorization policy.

Implements v7 §4.3:
- Step 1: NFKC normalize, collapse Unicode whitespace/parentheses, casefold,
  and classify via ``holding_broker_scope`` (``futu`` / ``non_futu`` / ``unknown``).
- Step 2: Decide write permission by operation type:
  * Manual holding create / patch / batch-snapshot: rejects Futu (all aliases)
    and ``futu_sync`` rows, rejects unknown brokers, rejects same-account width /
    case / whitespace / semantic-family collisions.
  * External cash-flow create: allows managed Futu accounts with canonical
    ``"富途"`` (``raw_broker.strip() == "富途"``) into the posting-proof flow,
    rejects non-canonical Futu aliases (422 ``NON_CANONICAL_FUTU_BROKER``),
    rejects unmanaged Futu names (409 ``AMBIGUOUS_FUTU_BROKER_ALIAS``), and
    allows non-Futu brokers without same-account ambiguous collisions.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Literal, Optional
import unicodedata

from src.domain.holding_values import (
    holding_broker_scope,
    strip_paired_outer_wrappers,
)


CANONICAL_FUTU_BROKER = "富途"
BrokerScope = Literal["futu", "non_futu", "unknown"]


class BrokerPolicyError(ValueError):
    """Structured broker identity / authorization violation."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.status_code = int(status_code)
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "status_code": self.status_code,
            "error": str(self),
            **({"details": dict(self.details)} if self.details else {}),
        }


@dataclass(frozen=True)
class BrokerIdentity:
    """Normalized broker identity preserving original trimmed form."""

    raw: str
    trimmed: str
    nfkc: str
    canonical_key: str
    scope: BrokerScope


@dataclass(frozen=True)
class BrokerPolicyDecision:
    """Authorized broker decision for one write operation."""

    allowed: bool
    identity: BrokerIdentity
    managed_futu: bool
    canonical_broker: str


def normalize_broker_identity(raw_broker: Any) -> BrokerIdentity:
    """Normalize a broker string via NFKC, whitespace/bracket folding, and casefold."""
    if not isinstance(raw_broker, str):
        return BrokerIdentity(
            raw="" if raw_broker is None else str(raw_broker),
            trimmed="",
            nfkc="",
            canonical_key="",
            scope="unknown",
        )
    trimmed = raw_broker.strip()
    if not trimmed:
        return BrokerIdentity(
            raw=raw_broker,
            trimmed="",
            nfkc="",
            canonical_key="",
            scope="unknown",
        )
    nfkc = unicodedata.normalize("NFKC", trimmed)
    folded_brackets = nfkc.replace("（", "(").replace("）", ")")
    compact = "".join(ch for ch in folded_brackets if not ch.isspace())
    unwrapped = strip_paired_outer_wrappers(compact)
    canonical_key = (unwrapped or compact).casefold()
    scope_raw = holding_broker_scope(unwrapped or compact)
    scope: BrokerScope = (
        scope_raw if scope_raw in {"futu", "non_futu", "unknown"} else "unknown"
    )
    return BrokerIdentity(
        raw=raw_broker,
        trimmed=trimmed,
        nfkc=nfkc,
        canonical_key=canonical_key,
        scope=scope,
    )


def find_account_broker_conflicts(
    identity: BrokerIdentity,
    existing_brokers: Iterable[str],
) -> list[dict[str, str]]:
    """Detect same-account physical whitespace, width/case, or Futu semantic-family collisions."""
    conflicts: list[dict[str, str]] = []
    seen_raw: set[str] = set()
    for raw_existing in existing_brokers:
        if not isinstance(raw_existing, str) or not raw_existing.strip():
            continue
        if raw_existing in seen_raw:
            continue
        seen_raw.add(raw_existing)
        # Exact physical key match is the SAME broker identity (allowed for multi-asset holdings).
        if raw_existing == identity.trimmed:
            continue
        existing = normalize_broker_identity(raw_existing)
        if not existing.trimmed:
            continue
        if existing.trimmed == identity.trimmed:
            conflicts.append({
                "existing_broker": raw_existing,
                "reason": "broker_name_whitespace_conflict",
            })
            continue
        if identity.scope == "futu" and existing.scope == "futu":
            conflicts.append({
                "existing_broker": raw_existing,
                "reason": "futu_semantic_family_conflict",
            })
            continue
        if identity.canonical_key and existing.canonical_key == identity.canonical_key:
            conflicts.append({
                "existing_broker": raw_existing,
                "reason": "broker_name_normalization_conflict",
            })
    return conflicts


def evaluate_manual_holding_broker_policy(
    *,
    raw_broker: Any,
    manages_cash: bool,
    existing_brokers: Iterable[str] = (),
    existing_row_data_source: Optional[str] = None,
) -> BrokerPolicyDecision:
    """Authorize a broker for manual holding create/patch/batch-snapshot writes."""
    identity = normalize_broker_identity(raw_broker)
    if existing_row_data_source == "futu_sync":
        raise BrokerPolicyError(
            f"holding row with data_source='futu_sync' (broker={identity.trimmed!r}) is read-only for manual edits",
            code="FUTU_MANAGED_HOLDING_READONLY",
            status_code=409,
            details={"broker": identity.trimmed, "data_source": existing_row_data_source},
        )
    if identity.scope == "unknown":
        raise BrokerPolicyError(
            f"invalid or ambiguous unknown broker identity: {raw_broker!r}",
            code="INVALID_BROKER_IDENTITY",
            status_code=422,
            details={"broker": raw_broker},
        )
    if identity.scope == "futu":
        if manages_cash:
            raise BrokerPolicyError(
                f"Futu-managed account holdings cannot be modified manually (broker={identity.trimmed!r})",
                code="FUTU_MANAGED_HOLDING_READONLY",
                status_code=409,
                details={"broker": identity.trimmed, "canonical_key": identity.canonical_key},
            )
        raise BrokerPolicyError(
            f"Futu broker name/alias is rejected on non-managed manual holding writes: {identity.trimmed!r}",
            code="AMBIGUOUS_FUTU_BROKER_ALIAS",
            status_code=409,
            details={"broker": identity.trimmed, "canonical_key": identity.canonical_key},
        )
    conflicts = find_account_broker_conflicts(identity, existing_brokers)
    if conflicts:
        raise BrokerPolicyError(
            f"broker {identity.trimmed!r} conflicts with existing broker(s) in account: "
            + ", ".join(item["existing_broker"] for item in conflicts),
            code="AMBIGUOUS_BROKER_NAME",
            status_code=409,
            details={"broker": identity.trimmed, "conflicts": conflicts},
        )
    return BrokerPolicyDecision(
        allowed=True,
        identity=identity,
        managed_futu=False,
        canonical_broker=identity.trimmed,
    )


def evaluate_manual_holding_patch_broker_policy(
    *,
    current_broker: Any,
    current_data_source: Optional[str],
    target_broker: Any,
    manages_cash: bool,
    existing_brokers: Iterable[str] = (),
) -> BrokerPolicyDecision:
    """Validate BOTH the existing row's broker/source and the target broker on PATCH."""
    evaluate_manual_holding_broker_policy(
        raw_broker=current_broker,
        manages_cash=manages_cash,
        existing_brokers=(),
        existing_row_data_source=current_data_source,
    )
    resolved_target = current_broker if target_broker is None else target_broker
    return evaluate_manual_holding_broker_policy(
        raw_broker=resolved_target,
        manages_cash=manages_cash,
        existing_brokers=existing_brokers,
        existing_row_data_source=None,
    )


def evaluate_cash_flow_broker_policy(
    *,
    raw_broker: Any,
    manages_cash: bool,
    existing_brokers: Iterable[str] = (),
) -> BrokerPolicyDecision:
    """Authorize a broker for external cash-flow creation (POST /cash-flows)."""
    identity = normalize_broker_identity(raw_broker)
    if identity.scope == "unknown":
        raise BrokerPolicyError(
            f"invalid or unknown broker identity for cash flow: {raw_broker!r}",
            code="INVALID_BROKER_IDENTITY",
            status_code=422,
            details={"broker": raw_broker},
        )
    if identity.scope == "futu":
        if not manages_cash:
            raise BrokerPolicyError(
                f"unmanaged account cannot register Futu cash flow: {identity.trimmed!r}",
                code="AMBIGUOUS_FUTU_BROKER_ALIAS",
                status_code=409,
                details={"broker": identity.trimmed, "manages_cash": False},
            )
        if identity.trimmed != CANONICAL_FUTU_BROKER:
            raise BrokerPolicyError(
                f"managed Futu cash flow must use canonical broker name {CANONICAL_FUTU_BROKER!r}, "
                f"got {identity.trimmed!r}",
                code="NON_CANONICAL_FUTU_BROKER",
                status_code=422,
                details={"broker": identity.trimmed, "expected_broker": CANONICAL_FUTU_BROKER},
            )
        conflicts = find_account_broker_conflicts(identity, existing_brokers)
        if conflicts:
            raise BrokerPolicyError(
                f"account contains conflicting Futu broker aliases alongside {CANONICAL_FUTU_BROKER!r}: "
                + ", ".join(item["existing_broker"] for item in conflicts),
                code="AMBIGUOUS_BROKER_NAME",
                status_code=409,
                details={"broker": identity.trimmed, "conflicts": conflicts},
            )
        return BrokerPolicyDecision(
            allowed=True,
            identity=identity,
            managed_futu=True,
            canonical_broker=CANONICAL_FUTU_BROKER,
        )

    conflicts = find_account_broker_conflicts(identity, existing_brokers)
    if conflicts:
        raise BrokerPolicyError(
            f"broker {identity.trimmed!r} conflicts with existing broker(s) in account: "
            + ", ".join(item["existing_broker"] for item in conflicts),
            code="AMBIGUOUS_BROKER_NAME",
            status_code=409,
            details={"broker": identity.trimmed, "conflicts": conflicts},
        )
    return BrokerPolicyDecision(
        allowed=True,
        identity=identity,
        managed_futu=False,
        canonical_broker=identity.trimmed,
    )


__all__ = [
    "BrokerIdentity",
    "BrokerPolicyDecision",
    "BrokerPolicyError",
    "BrokerScope",
    "CANONICAL_FUTU_BROKER",
    "evaluate_cash_flow_broker_policy",
    "evaluate_manual_holding_broker_policy",
    "evaluate_manual_holding_patch_broker_policy",
    "find_account_broker_conflicts",
    "normalize_broker_identity",
]
