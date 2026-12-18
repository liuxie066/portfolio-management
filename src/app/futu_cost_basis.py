"""One source-bound decision for the narrowly authorized Futu float exception.

Raw snapshots are never replaced or rewritten. Missing activity evidence keeps
strict source precision; this is not a readback tolerance.
"""
from dataclasses import dataclass
from decimal import Decimal
import math
from typing import Any

from src.domain.holding_mutations import holding_state_digest
from src.domain.holding_values import canonical_holding_number
from src.domain.holdings import ProviderNumericFact


class FutuPositionProofError(ValueError):
    def __init__(self, fields, differences=()):
        self.fields = frozenset(fields)
        self.differences = tuple(differences)
        super().__init__(f'Futu final position exact readback mismatch: fields={sorted(fields)}')


@dataclass(frozen=True)
class FutuPositionTarget:
    asset_id: str
    account: str
    broker: str
    asset_type: Any
    currency: str
    quantity: Decimal
    avg_cost: Decimal | None
    contract_multiplier: int | None
    record_id: str | None
    allow_missing: bool


@dataclass(frozen=True)
class AdoptedPosition:
    raw_position: Any
    adopted_cost: Decimal
    baseline_digest: str
    baseline_record_id: str | None

    def __getattr__(self, name):
        return getattr(self.raw_position, name)

    @property
    def exact_average_cost(self):
        return self.adopted_cost


@dataclass(frozen=True)
class CostDecisionSnapshot:
    raw_snapshot: Any
    positions: tuple
    cost_basis_decisions: tuple

    def __getattr__(self, name):
        return getattr(self.raw_snapshot, name)


def can_adopt_cost(position, current, *, account, broker, descriptor):
    raw = position.average_cost_fact.raw
    old = current.exact_avg_cost
    if type(raw) is not float or not math.isfinite(raw) or raw < 0 or old is None or not old.is_finite() or old < 0:
        return False
    if (current.account != account or current.broker != broker
            or current.asset_id != position.asset_id
            or current.asset_type != descriptor[0] or current.currency != descriptor[1]
            or not position.currency_explicit or not position.currency_valid
            or not position.raw_code.startswith(f'{position.market}.')
            or broker != '富途'
            or current.contract_multiplier != position.contract_multiplier):
        return False
    expected_currency = {'HK': 'HKD', 'US': 'USD', 'SH': 'CNY', 'SZ': 'CNY', 'CN': 'CNY'}.get(position.market)
    code = position.asset_id if position.security_type in {'DRVT', 'OPTION'} else f'{position.market}.{position.asset_id}'
    if position.currency != expected_currency or position.raw_code != code:
        return False
    quantity = position.exact_quantity
    if quantity is None:
        return False
    if position.position_side == 'SHORT':
        quantity = -abs(quantity)
    if quantity == 0 or current.exact_quantity != quantity:
        return False
    text = canonical_holding_number(old)
    if len(text.partition('.')[2]) > 8:
        return False
    base = float(old)
    if not math.isfinite(base) or Decimal(str(base)) != old:
        return False
    if raw not in (math.nextafter(base, math.inf), math.nextafter(base, -math.inf)):
        return False
    # These five actual position_list_query columns must all be valid and zero.
    activity = position.trade_activity
    required = {'today_buy_qty', 'today_sell_qty', 'today_buy_val', 'today_sell_val', 'today_trd_val'}
    if not required <= activity.keys():
        return False
    if any(ProviderNumericFact.parse(value).decimal_value != 0 for value in activity.values()):
        return False
    # An application/source signal, not an invented OpenD adjustment field.
    if position.known_cost_adjustment is not False:
        return False
    return True


def adopt_position(position, current):
    return AdoptedPosition(position, current.exact_avg_cost,
                           holding_state_digest(current), current.record_id)
