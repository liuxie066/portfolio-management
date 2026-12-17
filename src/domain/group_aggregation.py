"""Mathematically closed 80-digit Decimal aggregation for account groups and distributions.

Implements v7 §3.1(3) & §4.2:
- Completely independent from OM V1 ``merge_holdings_data`` / ``build_asset_distribution``.
- All multiplications, additions/cancellations, and weight divisions execute inside
  ``decimal.localcontext(prec=80)`` after stable ``(account, broker, asset_id)`` ordering.
- Missing prices, missing FX, or failed member accounts keep ``total_value_cny = None``
  and ``weight = None`` (never zero-filling or normalizing partial weights to 100%).
- Never emits composite group ``nav``, ``shares``, ``return_pct``, ``mtd_return_pct``,
  or ``ytd_return_pct``; always sets ``composite_nav_supported = False``.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Any, Iterable, Mapping, Optional, Sequence

from src.domain.holding_values import canonical_holding_number
from src.models import FUTU_PENDING_ASSET_ID
from src.storage.sqlite.connection import (
    is_cash_like_holding,
    parse_strict_decimal,
    validate_contract_multiplier,
    validate_holding_quantity,
    validate_price_or_cost,
)


AGGREGATION_DECIMAL_PREC = 80
VALUE_QUANT = Decimal("0.01")
WEIGHT_QUANT = Decimal("0.000001")

FORBIDDEN_COMPOSITE_KEYS = frozenset({
    "nav",
    "shares",
    "return_pct",
    "mtd_return_pct",
    "ytd_return_pct",
})


@dataclass(frozen=True)
class ValuationRow:
    """One holding valuation row in exact Decimal form for group/account aggregation."""

    account: str
    broker: str
    asset_id: str
    asset_name: str
    asset_type: str
    currency: str
    quantity: Decimal
    unit_price: Optional[Decimal] = None
    cny_price: Optional[Decimal] = None
    contract_multiplier: Optional[int] = None
    market_value_cny: Optional[Decimal] = None
    asset_class: Optional[str] = None
    industry: Optional[str] = None
    price_status: Optional[str] = None
    fx_currency: Optional[str] = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "ValuationRow":
        account = str(raw.get("account") or "").strip()
        broker = str(raw.get("broker") or "").strip()
        asset_id = str(raw.get("asset_id") or "").strip()
        asset_name = str(raw.get("asset_name") or asset_id).strip()
        asset_type = str(raw.get("asset_type") or "").strip().lower()
        currency = str(raw.get("currency") or "").strip().upper()
        if not account or not broker or not asset_id or not asset_type or not currency:
            raise ValueError("ValuationRow requires non-empty account, broker, asset_id, asset_type, currency")

        cash_like = is_cash_like_holding(asset_id, asset_type)
        qty = validate_holding_quantity(raw["quantity"], is_cash_like=cash_like, field_name="quantity")

        raw_unit_price = raw.get("unit_price")
        unit_price = (
            validate_price_or_cost(raw_unit_price, field_name="unit_price", allow_zero=True)
            if raw_unit_price not in (None, "")
            else None
        )
        raw_cny_price = raw.get("cny_price")
        cny_price = (
            validate_price_or_cost(raw_cny_price, field_name="cny_price", allow_zero=True)
            if raw_cny_price not in (None, "")
            else None
        )
        raw_mult = raw.get("contract_multiplier")
        mult = (
            validate_contract_multiplier(raw_mult, field_name="contract_multiplier")
            if raw_mult not in (None, "")
            else None
        )
        raw_mv = raw.get("market_value_cny")
        mv = (
            parse_strict_decimal(raw_mv, field_name="market_value_cny")
            if raw_mv not in (None, "")
            else None
        )
        return cls(
            account=account,
            broker=broker,
            asset_id=asset_id,
            asset_name=asset_name,
            asset_type=asset_type,
            currency=currency,
            quantity=qty,
            unit_price=unit_price,
            cny_price=cny_price,
            contract_multiplier=mult,
            market_value_cny=mv,
            asset_class=(str(raw["asset_class"]).strip() if raw.get("asset_class") else None),
            industry=(str(raw["industry"]).strip() if raw.get("industry") else None),
            price_status=(str(raw["price_status"]).strip() if raw.get("price_status") else None),
            fx_currency=(str(raw["fx_currency"]).strip().upper() if raw.get("fx_currency") else None),
        )


def _quantize_money_80(value: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = AGGREGATION_DECIMAL_PREC
        quantized = value.quantize(VALUE_QUANT, rounding=ROUND_HALF_UP)
        if quantized == 0:
            quantized = Decimal("0.00")
        return format(quantized, "f")


def _quantize_weight_80(numerator: Decimal, denominator: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = AGGREGATION_DECIMAL_PREC
        ratio = numerator / denominator
        quantized = ratio.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_UP)
        if quantized == 0:
            quantized = Decimal("0.000000")
        return format(quantized, "f")


def _exact_row_market_value(row: ValuationRow) -> Optional[Decimal]:
    """Compute exact row CNY market value inside 80-digit Decimal context."""
    with localcontext() as ctx:
        ctx.prec = AGGREGATION_DECIMAL_PREC
        if row.asset_id.upper() == FUTU_PENDING_ASSET_ID and (
            row.asset_id != FUTU_PENDING_ASSET_ID
            or row.asset_type != "other"
            or row.currency != "CNY"
        ):
            return None
        if row.asset_type == "option" and (
            row.contract_multiplier is None
            or isinstance(row.contract_multiplier, bool)
            or not isinstance(row.contract_multiplier, int)
            or row.contract_multiplier <= 0
        ):
            return None
        if row.market_value_cny is not None:
            return +row.market_value_cny
        if row.cny_price is not None:
            multiplier = (
                Decimal(row.contract_multiplier)
                if row.asset_type == "option"
                else Decimal("1")
            )
            return row.quantity * row.cny_price * multiplier
        return None


def _coerce_row(item: ValuationRow | Mapping[str, Any]) -> ValuationRow:
    if isinstance(item, ValuationRow):
        # Re-validate domain constraints so direct construction cannot bypass bounds.
        cash_like = is_cash_like_holding(item.asset_id, item.asset_type)
        qty = validate_holding_quantity(item.quantity, is_cash_like=cash_like, field_name="quantity")
        unit_price = (
            validate_price_or_cost(item.unit_price, field_name="unit_price", allow_zero=True)
            if item.unit_price is not None
            else None
        )
        cny_price = (
            validate_price_or_cost(item.cny_price, field_name="cny_price", allow_zero=True)
            if item.cny_price is not None
            else None
        )
        mult = (
            validate_contract_multiplier(item.contract_multiplier, field_name="contract_multiplier")
            if item.contract_multiplier is not None
            else None
        )
        mv = (
            parse_strict_decimal(item.market_value_cny, field_name="market_value_cny")
            if item.market_value_cny is not None
            else None
        )
        return ValuationRow(
            account=item.account,
            broker=item.broker,
            asset_id=item.asset_id,
            asset_name=item.asset_name,
            asset_type=item.asset_type,
            currency=item.currency,
            quantity=qty,
            unit_price=unit_price,
            cny_price=cny_price,
            contract_multiplier=mult,
            market_value_cny=mv,
            asset_class=item.asset_class,
            industry=item.industry,
            price_status=item.price_status,
            fx_currency=item.fx_currency,
        )
    return ValuationRow.from_mapping(item)


def aggregate_group_holdings(
    rows: Iterable[ValuationRow | Mapping[str, Any]],
    *,
    account_ids: Optional[Sequence[str]] = None,
    failed_accounts: Sequence[Mapping[str, Any]] = (),
    extra_missing_price_codes: Iterable[str] = (),
    extra_missing_fx_currencies: Iterable[str] = (),
    extra_stale_price_codes: Iterable[str] = (),
) -> dict[str, Any]:
    """Aggregate holdings across accounts/brokers with 80-digit exact Decimal arithmetic.

    Guarantees:
    - Stable sorting by ``(account, broker, asset_id)`` before summation.
    - Exact 80-digit intermediate accumulation with zero cent loss or ``InvalidOperation``.
    - Honest null propagation for unpriced items, missing FX, and failed member accounts.
    - No composite group NAV, shares, or returns.
    """
    normalized_rows = [_coerce_row(item) for item in rows]
    normalized_rows.sort(key=lambda r: (r.account, r.broker, r.asset_id))

    failed_list = [dict(item) for item in failed_accounts]
    failed_account_ids = {
        str(item.get("account") or item.get("account_id") or "").strip()
        for item in failed_list
        if str(item.get("account") or item.get("account_id") or "").strip()
    }

    missing_price_codes: set[str] = {str(c).strip() for c in extra_missing_price_codes if str(c).strip()}
    missing_fx_currencies: set[str] = {str(c).strip().upper() for c in extra_missing_fx_currencies if str(c).strip()}
    stale_price_codes: set[str] = {str(c).strip() for c in extra_stale_price_codes if str(c).strip()}

    priced_holding_count = 0
    unpriced_holding_count = 0

    with localcontext() as ctx:
        ctx.prec = AGGREGATION_DECIMAL_PREC
        priced_exact_total = Decimal("0")

        asset_buckets: dict[str, dict[str, Any]] = {}
        type_buckets: dict[str, dict[str, Any]] = {}
        account_buckets: dict[str, dict[str, Any]] = {}

        if account_ids is not None:
            for acc in account_ids:
                cleaned = str(acc).strip()
                if cleaned and cleaned not in account_buckets:
                    account_buckets[cleaned] = {
                        "account_id": cleaned,
                        "priced_exact": Decimal("0"),
                        "priced_count": 0,
                        "unpriced_count": 0,
                        "failed": cleaned in failed_account_ids,
                    }

        for row in normalized_rows:
            exact_mv = _exact_row_market_value(row)
            status_tag = (row.price_status or "").strip().lower()
            if status_tag == "stale":
                stale_price_codes.add(row.asset_id)

            if exact_mv is None:
                unpriced_holding_count += 1
                if status_tag == "missing_fx" or row.fx_currency:
                    missing_fx_currencies.add(row.fx_currency or row.currency)
                else:
                    missing_price_codes.add(row.asset_id)
            else:
                priced_holding_count += 1
                priced_exact_total += exact_mv

            # Per-asset bucket (merge same asset_id across accounts/brokers)
            asset_bucket = asset_buckets.get(row.asset_id)
            if asset_bucket is None:
                asset_bucket = {
                    "asset_id": row.asset_id,
                    "asset_name": row.asset_name,
                    "asset_type": row.asset_type,
                    "currency": row.currency,
                    "asset_class": row.asset_class,
                    "industry": row.industry,
                    "quantity_exact": Decimal("0"),
                    "mv_exact": Decimal("0"),
                    "has_unpriced": False,
                    "breakdown": [],
                }
                asset_buckets[row.asset_id] = asset_bucket
            asset_bucket["quantity_exact"] += row.quantity
            if exact_mv is None:
                asset_bucket["has_unpriced"] = True
            else:
                asset_bucket["mv_exact"] += exact_mv
            effective_price_status = row.price_status
            if (
                exact_mv is None
                and effective_price_status in (None, "", "ok")
                and (row.cny_price is not None or row.market_value_cny is not None)
            ):
                effective_price_status = "invalid_contract"
            asset_bucket["breakdown"].append({
                "account": row.account,
                "broker": row.broker,
                "asset_id": row.asset_id,
                "currency": row.currency,
                "quantity": canonical_holding_number(row.quantity),
                "market_value_cny": _quantize_money_80(exact_mv) if exact_mv is not None else None,
                "valuation_status": "complete" if exact_mv is not None else "unpriced",
                "price_status": effective_price_status,
            })

            # Per-type bucket
            type_bucket = type_buckets.get(row.asset_type)
            if type_bucket is None:
                type_bucket = {
                    "asset_type": row.asset_type,
                    "priced_exact": Decimal("0"),
                    "priced_count": 0,
                    "unpriced_count": 0,
                }
                type_buckets[row.asset_type] = type_bucket
            if exact_mv is None:
                type_bucket["unpriced_count"] += 1
            else:
                type_bucket["priced_count"] += 1
                type_bucket["priced_exact"] += exact_mv

            # Per-account bucket
            acc_bucket = account_buckets.get(row.account)
            if acc_bucket is None:
                acc_bucket = {
                    "account_id": row.account,
                    "priced_exact": Decimal("0"),
                    "priced_count": 0,
                    "unpriced_count": 0,
                    "failed": row.account in failed_account_ids,
                }
                account_buckets[row.account] = acc_bucket
            if exact_mv is None:
                acc_bucket["unpriced_count"] += 1
            else:
                acc_bucket["priced_count"] += 1
                acc_bucket["priced_exact"] += exact_mv

        is_complete = (len(failed_list) == 0) and (unpriced_holding_count == 0)
        can_compute_weights = is_complete and priced_exact_total > 0

        priced_total_str = _quantize_money_80(priced_exact_total)
        total_value_str = priced_total_str if is_complete else None

        holdings_out: list[dict[str, Any]] = []
        for asset_id in sorted(asset_buckets):
            bucket = asset_buckets[asset_id]
            has_unpriced = bool(bucket["has_unpriced"])
            row_exact_mv: Optional[Decimal] = None if has_unpriced else bucket["mv_exact"]
            mv_str = _quantize_money_80(row_exact_mv) if row_exact_mv is not None else None
            weight_str = (
                _quantize_weight_80(row_exact_mv, priced_exact_total)
                if (can_compute_weights and row_exact_mv is not None)
                else None
            )
            holdings_out.append({
                "asset_id": bucket["asset_id"],
                "asset_name": bucket["asset_name"],
                "asset_type": bucket["asset_type"],
                "currency": bucket["currency"],
                "asset_class": bucket["asset_class"],
                "industry": bucket["industry"],
                "quantity": canonical_holding_number(bucket["quantity_exact"]),
                "market_value_cny": mv_str,
                "weight": weight_str,
                "valuation_status": "partial" if has_unpriced else "complete",
                "breakdown": bucket["breakdown"],
                "_sort_mv": row_exact_mv,
            })
        # Deterministic sort: priced rows descending by exact market value, then asset_id;
        # unpriced rows after priced rows ordered by asset_id.
        holdings_out.sort(
            key=lambda item: (
                0 if item["_sort_mv"] is not None else 1,
                -(item["_sort_mv"] if item["_sort_mv"] is not None else Decimal("0")),
                item["asset_id"],
            )
        )
        for item in holdings_out:
            item.pop("_sort_mv", None)

        by_type_out: list[dict[str, Any]] = []
        for asset_type in sorted(type_buckets):
            tb = type_buckets[asset_type]
            tb_complete = tb["unpriced_count"] == 0
            tb_mv_exact = tb["priced_exact"] if tb_complete else None
            by_type_out.append({
                "asset_type": asset_type,
                "priced_holding_count": tb["priced_count"],
                "unpriced_holding_count": tb["unpriced_count"],
                "priced_value_cny": _quantize_money_80(tb["priced_exact"]),
                "market_value_cny": _quantize_money_80(tb_mv_exact) if tb_mv_exact is not None else None,
                "weight": (
                    _quantize_weight_80(tb_mv_exact, priced_exact_total)
                    if (can_compute_weights and tb_mv_exact is not None)
                    else None
                ),
                "valuation_status": "complete" if tb_complete else "partial",
            })

        ordered_acc_ids = (
            list(dict.fromkeys(str(a).strip() for a in account_ids if str(a).strip()))
            if account_ids is not None
            else sorted(account_buckets)
        )
        for extra_acc in sorted(account_buckets):
            if extra_acc not in ordered_acc_ids:
                ordered_acc_ids.append(extra_acc)

        by_account_out: list[dict[str, Any]] = []
        for acc_id in ordered_acc_ids:
            ab = account_buckets[acc_id]
            ab_complete = (not ab["failed"]) and (ab["unpriced_count"] == 0)
            ab_mv_exact = ab["priced_exact"] if ab_complete else None
            if ab["failed"]:
                acc_status = "failed"
            elif ab["unpriced_count"] > 0:
                acc_status = "partial"
            else:
                acc_status = "complete"
            by_account_out.append({
                "account_id": acc_id,
                "priced_holding_count": ab["priced_count"],
                "unpriced_holding_count": ab["unpriced_count"],
                "priced_total_value_cny": _quantize_money_80(ab["priced_exact"]),
                "total_value_cny": _quantize_money_80(ab_mv_exact) if ab_mv_exact is not None else None,
                "weight": (
                    _quantize_weight_80(ab_mv_exact, priced_exact_total)
                    if (can_compute_weights and ab_mv_exact is not None)
                    else None
                ),
                "valuation_status": acc_status,
            })

    if is_complete:
        comp_status = "complete"
    elif priced_holding_count == 0 and (unpriced_holding_count > 0 or failed_list):
        comp_status = "unavailable"
    else:
        comp_status = "partial"

    return {
        "composite_nav_supported": False,
        "priced_total_value_cny": priced_total_str,
        "total_value_cny": total_value_str,
        "holdings": holdings_out,
        "by_type": by_type_out,
        "by_account": by_account_out,
        "valuation_completeness": {
            "status": comp_status,
            "priced_holding_count": priced_holding_count,
            "unpriced_holding_count": unpriced_holding_count,
            "failed_accounts": failed_list,
            "missing_price_codes": sorted(missing_price_codes),
            "missing_fx_currencies": sorted(missing_fx_currencies),
            "stale_price_codes": sorted(stale_price_codes),
        },
    }


def aggregate_account_distribution(
    rows: Iterable[ValuationRow | Mapping[str, Any]],
    *,
    account_id: str,
    extra_missing_price_codes: Iterable[str] = (),
    extra_missing_fx_currencies: Iterable[str] = (),
    extra_stale_price_codes: Iterable[str] = (),
) -> dict[str, Any]:
    """Lossless 80-digit Decimal distribution for a single account."""
    result = aggregate_group_holdings(
        rows,
        account_ids=[account_id],
        failed_accounts=(),
        extra_missing_price_codes=extra_missing_price_codes,
        extra_missing_fx_currencies=extra_missing_fx_currencies,
        extra_stale_price_codes=extra_stale_price_codes,
    )
    return {
        "account_id": account_id,
        "priced_total_value_cny": result["priced_total_value_cny"],
        "total_value_cny": result["total_value_cny"],
        "by_asset": result["holdings"],
        "by_type": result["by_type"],
        "valuation_completeness": result["valuation_completeness"],
    }


__all__ = [
    "AGGREGATION_DECIMAL_PREC",
    "FORBIDDEN_COMPOSITE_KEYS",
    "VALUE_QUANT",
    "WEIGHT_QUANT",
    "ValuationRow",
    "aggregate_account_distribution",
    "aggregate_group_holdings",
]
