"""Snapshot models for auditability.

This module intentionally keeps the snapshot schema minimal and stable.
Snapshots are written at NAV record time to make each NAV point reproducible.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Any, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from .models import _quantize_decimal, MONEY_QUANT

QUANTITY_QUANT = Decimal("0.000000000001")
_SNAPSHOT_EXACT_REBUILD_FIELDS = frozenset({
    "quantity",
    "price",
    "cny_price",
    "market_value_cny",
    "avg_cost",
    "contract_multiplier",
})


class HoldingSnapshot(BaseModel):
    """A per-day holding snapshot row (one asset per row).

    Business key (recommended): (as_of, account, asset_id, broker)
    """

    record_id: Optional[str] = None

    as_of: str = Field(..., description="Business date (Asia/Shanghai) as YYYY-MM-DD")
    account: str
    asset_id: str
    broker: str

    quantity: float
    currency: str

    # Pricing used for valuation
    price: float
    cny_price: float
    market_value_cny: float

    # Optional metadata
    dedup_key: str
    asset_name: Optional[str] = None
    avg_cost: Optional[float] = None
    contract_multiplier: Optional[int] = Field(None, gt=0)
    source: Optional[str] = None
    remark: Optional[str] = None

    _exact_quantity: Optional[Decimal] = PrivateAttr(default=None)
    _exact_price: Optional[Decimal] = PrivateAttr(default=None)
    _exact_cny_price: Optional[Decimal] = PrivateAttr(default=None)
    _exact_market_value_cny: Optional[Decimal] = PrivateAttr(default=None)
    _exact_avg_cost: Optional[Decimal] = PrivateAttr(default=None)

    model_config = ConfigDict(frozen=True, allow_inf_nan=False, extra='forbid')

    @model_validator(mode='wrap')
    @classmethod
    def _validate_with_exact_decimals(cls, data: Any, handler: Any):
        if isinstance(data, HoldingSnapshot):
            instance = handler(data)
            instance._exact_quantity = data._exact_quantity
            instance._exact_price = data._exact_price
            instance._exact_cny_price = data._exact_cny_price
            instance._exact_market_value_cny = data._exact_market_value_cny
            instance._exact_avg_cost = data._exact_avg_cost
            return instance
        raw_map = data if isinstance(data, Mapping) else {}
        raw_qty = raw_map.get("quantity")
        raw_price = raw_map.get("price")
        raw_cny_price = raw_map.get("cny_price")
        raw_mv = raw_map.get("market_value_cny")
        raw_avg = raw_map.get("avg_cost")
        instance = handler(data)
        with localcontext() as ctx:
            ctx.prec = 80
            if raw_qty is not None:
                instance._exact_quantity = (
                    raw_qty if isinstance(raw_qty, Decimal) else Decimal(str(raw_qty))
                )
            if raw_price is not None:
                instance._exact_price = (
                    raw_price if isinstance(raw_price, Decimal) else Decimal(str(raw_price))
                )
            if raw_cny_price is not None:
                instance._exact_cny_price = (
                    raw_cny_price
                    if isinstance(raw_cny_price, Decimal)
                    else Decimal(str(raw_cny_price))
                )
            if raw_mv is not None:
                instance._exact_market_value_cny = (
                    raw_mv if isinstance(raw_mv, Decimal) else Decimal(str(raw_mv))
                )
            if raw_avg is not None:
                instance._exact_avg_cost = (
                    raw_avg if isinstance(raw_avg, Decimal) else Decimal(str(raw_avg))
                )
        instance._check_replayable_market_value()
        return instance

    def model_copy(
        self,
        *,
        update: Optional[Mapping[str, Any]] = None,
        deep: bool = False,
    ) -> "HoldingSnapshot":
        update_dict = dict(update) if update else None
        if not update_dict or not (set(update_dict) & _SNAPSHOT_EXACT_REBUILD_FIELDS):
            copied = super().model_copy(update=update_dict, deep=deep)
            copied._exact_quantity = self._exact_quantity
            copied._exact_price = self._exact_price
            copied._exact_cny_price = self._exact_cny_price
            copied._exact_market_value_cny = self._exact_market_value_cny
            copied._exact_avg_cost = self._exact_avg_cost
            return copied
        base_data = self.model_dump(mode="python")
        base_data["quantity"] = self.exact_quantity
        base_data["price"] = self.exact_price
        base_data["cny_price"] = self.exact_cny_price
        base_data["market_value_cny"] = self.exact_market_value_cny
        base_data["avg_cost"] = self.exact_avg_cost
        rebuilt = type(self).model_validate({**base_data, **update_dict})
        return rebuilt.model_copy(deep=True) if deep else rebuilt

    @property
    def exact_quantity(self) -> Decimal:
        if self._exact_quantity is not None:
            return self._exact_quantity
        return Decimal(str(self.quantity))

    @property
    def exact_price(self) -> Decimal:
        return self._exact_price if self._exact_price is not None else Decimal(str(self.price))

    @property
    def exact_cny_price(self) -> Decimal:
        return (
            self._exact_cny_price
            if self._exact_cny_price is not None
            else Decimal(str(self.cny_price))
        )

    @property
    def exact_market_value_cny(self) -> Decimal:
        if self._exact_market_value_cny is not None:
            return self._exact_market_value_cny
        return Decimal(str(self.market_value_cny)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    @property
    def exact_avg_cost(self) -> Optional[Decimal]:
        if self.avg_cost is None and self._exact_avg_cost is None:
            return None
        if self._exact_avg_cost is not None:
            return self._exact_avg_cost
        return Decimal(str(self.avg_cost)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    @field_validator(
        'as_of', 'account', 'asset_id', 'broker', 'currency', 'dedup_key',
        mode='before',
    )
    @classmethod
    def _require_nonblank_text(cls, v, info):
        value = str(v or '').strip()
        if not value:
            raise ValueError(f'{info.field_name} must be nonblank')
        return value

    @field_validator('quantity', mode='before')
    @classmethod
    def _quantize_quantity(cls, v):
        value = v if isinstance(v, Decimal) else Decimal(str(v))
        if not value.is_finite():
            raise ValueError('quantity must be a finite number')
        with localcontext() as ctx:
            ctx.prec = 80
            normalized = value.quantize(QUANTITY_QUANT, rounding=ROUND_HALF_UP)
        if normalized == 0:
            raise ValueError('quantity must be nonzero after normalization')
        return float(normalized)

    @field_validator('price', 'cny_price', mode='before')
    @classmethod
    def _preserve_unit_price_precision(cls, v, info):
        if v is None:
            raise ValueError(f'{info.field_name} is required')
        value = Decimal(str(v))
        if not value.is_finite():
            raise ValueError(f'{info.field_name} must be a finite number')
        if value < 0:
            raise ValueError(f'{info.field_name} must be nonnegative')
        return float(value)

    @field_validator('market_value_cny', mode='before')
    @classmethod
    def _quantize_market_value(cls, v):
        if v is None:
            raise ValueError('market_value_cny is required')
        value = Decimal(str(v))
        if not value.is_finite():
            raise ValueError('market_value_cny must be a finite number')
        return _quantize_decimal(value, MONEY_QUANT)

    @field_validator('avg_cost', mode='before')
    @classmethod
    def _quantize_avg_cost(cls, v):
        if v is None:
            return None
        value = Decimal(str(v))
        if not value.is_finite():
            raise ValueError('avg_cost must be a finite number')
        return _quantize_decimal(value, MONEY_QUANT)

    def _check_replayable_market_value(self):
        if (self.price == 0) != (self.cny_price == 0) or (
            self.price == 0 and self.contract_multiplier is None
        ):
            raise ValueError("zero price requires a priced option snapshot")
        with localcontext() as ctx:
            ctx.prec = 80
            qty = (
                self._exact_quantity.quantize(QUANTITY_QUANT, rounding=ROUND_HALF_UP)
                if self._exact_quantity is not None
                else Decimal(str(self.quantity))
            )
            cny_price = (
                self._exact_cny_price
                if self._exact_cny_price is not None
                else Decimal(str(self.cny_price))
            )
            expected = (qty * cny_price * (self.contract_multiplier or 1)).quantize(
                MONEY_QUANT, rounding=ROUND_HALF_UP
            )
            actual = (
                self._exact_market_value_cny.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                if self._exact_market_value_cny is not None
                else Decimal(str(self.market_value_cny)).quantize(
                    MONEY_QUANT,
                    rounding=ROUND_HALF_UP,
                )
            )
        if actual != expected:
            raise ValueError(
                'market_value_cny replay mismatch: '
                f'{qty} * {cny_price} -> {expected}, got {actual}'
            )
        return self
