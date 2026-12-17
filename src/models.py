"""
数据模型 (Pydantic v2)

变更记录:
- 删除遗留字段 (id)
- 保留运行时估值字段 (current_price, cny_price, market_value_cny, weight)，不持久化
- 新增 dedup_key 防重字段 (Transaction, CashFlow)
- Holding.broker 默认值从 None 改为 ""
- 精简 TransactionType 枚举
- 新增 dedup_key 生成工具函数
"""
import hashlib
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
from math import isfinite
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator
from typing import Optional, Dict, List, Any, Mapping


# ========== 常量 ==========

# 日期时间格式常量
DATETIME_FORMAT = '%Y-%m-%d %H:%M:%S'

MONEY_QUANT = Decimal('0.01')
NAV_QUANT = Decimal('0.000001')
WEIGHT_QUANT = Decimal('0.000001')


def _parse_exact_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    text = str(value).replace(",", "").strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return parsed if parsed.is_finite() else None


def _quantize_decimal(value: Any, quant: Decimal) -> Optional[float]:
    if value is None:
        return None
    return float(Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP))


# 现金资产ID常量
CASH_ASSET_ID = "CNY-CASH"      # 人民币现金
MMF_ASSET_ID = "CNY-MMF"        # 货币基金
FUTU_PENDING_ASSET_ID = "CNY-FUTU-PENDING"  # 富途人民币计价的汇总在途资产
USD_CASH_ASSET_ID = "USD-CASH"  # 美元现金
HKD_CASH_ASSET_ID = "HKD-CASH"  # 港币现金

# 现金资产ID集合（用于快速判断）
CASH_ASSET_IDS = {CASH_ASSET_ID, MMF_ASSET_ID, USD_CASH_ASSET_ID, HKD_CASH_ASSET_ID}


# ========== 枚举类型 ==========

class AssetType(str, Enum):
    """资产类型"""
    A_STOCK = "a_stock"
    HK_STOCK = "hk_stock"
    US_STOCK = "us_stock"

    # fund
    FUND = "fund"
    EXCHANGE_FUND = "exchange_fund"
    OTC_FUND = "otc_fund"
    CN_FUND = "cn_fund"
    US_FUND = "us_fund"
    HK_FUND = "hk_fund"

    CASH = "cash"
    MMF = "mmf"
    CRYPTO = "crypto"
    BOND = "bond"
    OTHER = "other"
    OPTION = "option"


class Currency(str, Enum):
    """币种枚举"""
    CNY = "CNY"  # 人民币
    USD = "USD"  # 美元
    HKD = "HKD"  # 港币


class MarketType(str, Enum):
    """市场类型枚举（用于缓存 TTL 计算）"""
    CN = "cn"      # A股
    HK = "hk"      # 港股
    US = "us"      # 美股
    FUND = "fund"  # 基金


class AssetClass(str, Enum):
    """资产类别（按市场/地域）"""
    CN_ASSET = "中国资产"
    US_ASSET = "美国资产"
    HK_ASSET = "港股资产"
    CASH = "现金"
    ALTERNATIVE = "另类资产"


class TransactionType(str, Enum):
    """交易类型"""
    BUY = "BUY"
    SELL = "SELL"
    DEPOSIT = "DEPOSIT"
    WITHDRAW = "WITHDRAW"


class Industry(str, Enum):
    """行业分类"""
    AI = "AI"
    ZHONGGAI = "中概"
    CONSUMPTION = "消费"
    ENERGY = "能源"
    SEMICONDUCTOR = "半导体"
    FINANCE = "金融"
    INTERNET = "互联网"
    TECH = "科技"
    HEALTHCARE = "医疗"
    REAL_ESTATE = "房地产"
    ENTERTAINMENT = "文体娱乐"
    INDEX = "非行业指数"
    CASH = "现金"
    BLOCKCHAIN = "区块链"
    OTHER = "其他"


# ========== 数据模型 ==========

class Holding(BaseModel):
    """持仓记录

    业务主键: (asset_id, account, broker)
    """
    record_id: Optional[str] = None

    # 核心字段
    asset_id: str = Field(..., description="资产代码")
    asset_name: str = Field(..., description="资产名称")
    asset_type: AssetType = Field(..., description="资产类型")
    account: str = Field(..., description="账户标识")
    broker: str = Field("", description="券商/平台")
    quantity: float = Field(0.0, description="持仓数量")
    avg_cost: Optional[float] = Field(None, description="平均成本价")
    contract_multiplier: Optional[int] = Field(None, gt=0, description="期权合约乘数")
    currency: str = Field(..., description="币种")

    # 分类
    asset_class: Optional[AssetClass] = None
    industry: Optional[Industry] = None

    # 可选元数据（保留飞书兼容）
    tag: Optional[List[str]] = Field(default_factory=list)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    # 运行时计算字段（calculate_valuation 写入，不持久化）
    current_price: Optional[float] = None
    cny_price: Optional[float] = None
    market_value_cny: Optional[float] = None
    weight: Optional[float] = None
    # SQLite 读侧精确 Decimal 文本与版本基线（不参与兼容 JSON/model_dump 序列化）
    _exact_decimal_state: Optional[Dict[str, Any]] = PrivateAttr(default=None)
    _exact_quantity: Optional[Decimal] = PrivateAttr(default=None)
    _exact_avg_cost: Optional[Decimal] = PrivateAttr(default=None)
    _quantity_from_float: bool = PrivateAttr(default=False)
    _avg_cost_from_float: bool = PrivateAttr(default=False)

    @model_validator(mode='wrap')
    @classmethod
    def _capture_exact_decimals(cls, data: Any, handler: Any):
        if isinstance(data, Holding):
            instance = handler(data)
            instance._exact_quantity = data._exact_quantity
            instance._exact_avg_cost = data._exact_avg_cost
            instance._quantity_from_float = data._quantity_from_float
            instance._avg_cost_from_float = data._avg_cost_from_float
            if isinstance(data._exact_decimal_state, Mapping):
                instance._exact_decimal_state = dict(data._exact_decimal_state)
            return instance

        raw_map = data if isinstance(data, Mapping) else {}
        has_raw_qty = "quantity" in raw_map
        raw_qty = raw_map.get("quantity")
        has_raw_avg = "avg_cost" in raw_map
        raw_avg = raw_map.get("avg_cost")
        instance = handler(data)
        if has_raw_qty and raw_qty is not None:
            parsed_qty = _parse_exact_decimal(raw_qty)
            if parsed_qty is not None:
                instance._exact_quantity = parsed_qty
                instance._quantity_from_float = isinstance(raw_qty, float)
        if has_raw_avg:
            if raw_avg is None or raw_avg == "":
                instance._exact_avg_cost = None
                instance._avg_cost_from_float = False
            else:
                parsed_avg = _parse_exact_decimal(raw_avg)
                if parsed_avg is not None:
                    instance._exact_avg_cost = parsed_avg
                    instance._avg_cost_from_float = isinstance(raw_avg, float)
        return instance

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "quantity":
            parsed = _parse_exact_decimal(value)
            from_float = isinstance(value, float)
            compat_val = float(parsed) if isinstance(value, (Decimal, str)) and parsed is not None else value
            super().__setattr__(name, compat_val)
            super().__setattr__("_exact_quantity", parsed)
            super().__setattr__("_quantity_from_float", from_float)
            return
        if name == "avg_cost":
            if value is None or value == "":
                super().__setattr__(name, None)
                super().__setattr__("_exact_avg_cost", None)
                super().__setattr__("_avg_cost_from_float", False)
                return
            parsed = _parse_exact_decimal(value)
            from_float = isinstance(value, float)
            compat_val = (
                _quantize_decimal(parsed, MONEY_QUANT)
                if isinstance(value, (Decimal, str)) and parsed is not None
                else value
            )
            super().__setattr__(name, compat_val)
            super().__setattr__("_exact_avg_cost", parsed)
            super().__setattr__("_avg_cost_from_float", from_float)
            return
        super().__setattr__(name, value)

    def model_copy(self, *, update: Optional[Mapping[str, Any]] = None, deep: bool = False) -> "Holding":
        update_dict = dict(update) if update else None
        raw_qty = None
        has_qty = False
        raw_avg = None
        has_avg = False
        if update_dict is not None:
            if "quantity" in update_dict:
                has_qty = True
                raw_qty = update_dict["quantity"]
                parsed = _parse_exact_decimal(raw_qty)
                if isinstance(raw_qty, (Decimal, str)) and parsed is not None:
                    update_dict["quantity"] = float(parsed)
            if "avg_cost" in update_dict:
                has_avg = True
                raw_avg = update_dict["avg_cost"]
                if raw_avg is None or raw_avg == "":
                    update_dict["avg_cost"] = None
                else:
                    parsed = _parse_exact_decimal(raw_avg)
                    if isinstance(raw_avg, (Decimal, str)) and parsed is not None:
                        update_dict["avg_cost"] = _quantize_decimal(parsed, MONEY_QUANT)
        copied = super().model_copy(update=update_dict, deep=deep)
        copied._exact_quantity = self._exact_quantity
        copied._exact_avg_cost = self._exact_avg_cost
        copied._quantity_from_float = self._quantity_from_float
        copied._avg_cost_from_float = self._avg_cost_from_float
        if isinstance(self._exact_decimal_state, Mapping):
            copied._exact_decimal_state = dict(self._exact_decimal_state)
        if has_qty:
            copied._exact_quantity = _parse_exact_decimal(raw_qty)
            copied._quantity_from_float = isinstance(raw_qty, float)
        if has_avg:
            if raw_avg is None or raw_avg == "":
                copied._exact_avg_cost = None
                copied._avg_cost_from_float = False
            else:
                copied._exact_avg_cost = _parse_exact_decimal(raw_avg)
                copied._avg_cost_from_float = isinstance(raw_avg, float)
        return copied

    @property
    def exact_quantity(self) -> Decimal:
        if self._exact_quantity is not None:
            return self._exact_quantity
        state = self._exact_decimal_state
        if isinstance(state, Mapping) and state.get("quantity") is not None:
            return Decimal(str(state["quantity"]))
        return Decimal(str(self.quantity))

    @property
    def exact_avg_cost(self) -> Optional[Decimal]:
        if self.avg_cost is None and self._exact_avg_cost is None:
            return None
        if self._exact_avg_cost is not None:
            return self._exact_avg_cost
        state = self._exact_decimal_state
        if isinstance(state, Mapping) and "avg_cost" in state:
            raw = state["avg_cost"]
            return Decimal(str(raw)) if raw is not None else None
        return Decimal(str(self.avg_cost)) if self.avg_cost is not None else None

    @field_validator('broker', mode='before')
    @classmethod
    def coerce_market(cls, v):
        return v if v is not None else ""

    @field_validator('avg_cost', mode='before')
    @classmethod
    def quantize_avg_cost(cls, v):
        return _quantize_decimal(v, MONEY_QUANT)

    model_config = ConfigDict(from_attributes=True)


class Transaction(BaseModel):
    """交易记录

    防重机制: request_id（调用方控制）+ dedup_key（内容指纹自动生成）
    """
    record_id: Optional[str] = None
    _was_replayed: bool = PrivateAttr(default=False)
    dedup_key: Optional[str] = Field(None, description="内容指纹，自动生成")
    request_id: Optional[str] = Field(None, description="调用方幂等键")

    # 核心字段
    tx_date: date = Field(..., description="交易日期")
    tx_type: TransactionType = Field(..., description="交易类型")
    asset_id: str = Field(..., description="资产代码")
    asset_name: Optional[str] = None
    asset_type: Optional[AssetType] = None
    account: str = Field(..., description="账户标识")
    broker: str = Field("", description="券商/平台")
    quantity: float = Field(..., description="数量(买入为正,卖出为负)")
    price: float = Field(..., description="成交价格")
    amount: Optional[float] = Field(None, description="成交金额(自动计算)")
    currency: str = Field(..., description="币种")
    fee: float = Field(0.0, description="手续费")
    remark: Optional[str] = None

    # 可选元数据（当前业务未使用，保留扩展性）
    tax: float = Field(0.0, description="税费(预留)")
    related_account: Optional[str] = Field(None, description="转账对方(预留)")
    source: str = Field("manual", description="来源")

    @field_validator('broker', mode='before')
    @classmethod
    def coerce_market(cls, v):
        return v if v is not None else ""

    @field_validator('price', 'fee', 'tax', mode='before')
    @classmethod
    def quantize_money_fields(cls, v):
        return _quantize_decimal(v, MONEY_QUANT)

    @field_validator('amount', mode='before')
    @classmethod
    def calculate_amount(cls, v, info):
        """优先量化显式传入的 amount；自动计算在 model_validator 中兜底。"""
        if v is not None:
            return _quantize_decimal(v, MONEY_QUANT)
        return None

    @model_validator(mode='after')
    def fill_amount(self):
        if self.amount is None and self.quantity is not None and self.price is not None:
            self.amount = _quantize_decimal(Decimal(str(self.quantity)) * Decimal(str(self.price)), MONEY_QUANT)
        return self

    @property
    def was_replayed(self) -> bool:
        return self._was_replayed

    def mark_replayed(self) -> None:
        self._was_replayed = True

    model_config = ConfigDict(from_attributes=True)


class ArchivedTransaction(BaseModel):
    """Strict observed row from the legacy read-only transactions table.

    This model deliberately does not inherit from ``Transaction``. Archive
    reads must preserve missing optional facts and must never activate the
    writable model's amount calculation or BUY/CNY/zero defaults.
    """

    record_id: str
    request_id: str
    dedup_key: str

    tx_date: date
    tx_type: TransactionType
    asset_id: str
    account: str
    quantity: float
    price: float
    currency: str

    asset_name: Optional[str] = None
    asset_type: Optional[str] = None
    market: Optional[str] = None
    amount: Optional[float] = None
    fee: Optional[float] = None
    remark: Optional[str] = None

    @field_validator(
        'record_id', 'request_id', 'dedup_key', 'asset_id', 'account', 'currency',
        mode='before',
    )
    @classmethod
    def require_nonblank_text(cls, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError('archive identity/core text must be nonblank')
        return value

    @field_validator('tx_date', mode='before')
    @classmethod
    def require_iso_text_date(cls, value):
        if not isinstance(value, str):
            raise ValueError('archive tx_date must be YYYY-MM-DD Text')
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError('archive tx_date must be YYYY-MM-DD Text') from exc
        if parsed.isoformat() != value:
            raise ValueError('archive tx_date must be canonical YYYY-MM-DD Text')
        return parsed

    @field_validator('tx_type', mode='before')
    @classmethod
    def require_text_transaction_type(cls, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError('archive tx_type must be nonblank Text')
        return value

    @field_validator('quantity', 'price', 'amount', 'fee', mode='before')
    @classmethod
    def require_finite_number_when_present(cls, value):
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError('archive numeric facts must be finite numbers')
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError('archive numeric facts must be finite numbers') from exc
        if not isfinite(parsed):
            raise ValueError('archive numeric facts must be finite numbers')
        return parsed

    model_config = ConfigDict(from_attributes=True, frozen=True, extra='forbid')


class CashFlow(BaseModel):
    """出入金记录输运对象。

    读取边界必须保留缺失状态，因此原始字段都允许 ``None``。
    业务代码不应直接把本模型当作可写或可聚合事实；应先通过
    ``CompletedCashFlowFacts`` 完成领域校验。
    """
    record_id: Optional[str] = None
    _was_replayed: bool = PrivateAttr(default=False)
    dedup_key: Optional[str] = Field(None, description="内容指纹，自动生成")

    # 核心字段
    flow_date: Optional[date] = Field(None, description="日期")
    account: Optional[str] = Field(None, description="账户")
    broker: Optional[str] = Field(None, description="券商（现金目标的必选路由）")
    amount: Optional[float] = Field(None, description="金额(正数入金,负数出金)")
    currency: Optional[str] = Field(None, description="币种")
    cny_amount: Optional[float] = None
    exchange_rate: Optional[float] = None
    flow_type: Optional[str] = Field(None, description="DEPOSIT/WITHDRAW")
    source: Optional[str] = None
    remark: Optional[str] = None
    updated_at: Optional[Any] = None

    @field_validator('amount', 'cny_amount', mode='before')
    @classmethod
    def quantize_money_fields(cls, v):
        return _quantize_decimal(v, MONEY_QUANT)

    @property
    def was_replayed(self) -> bool:
        return self._was_replayed

    def mark_replayed(self) -> None:
        self._was_replayed = True


class PriceCache(BaseModel):
    """价格缓存

    业务主键: asset_id
    """
    asset_id: str
    asset_name: Optional[str] = None
    asset_type: AssetType = AssetType.OTHER

    price: float
    currency: str
    cny_price: float

    change: Optional[float] = None
    change_pct: Optional[float] = None

    exchange_rate: Optional[float] = None
    data_source: Optional[str] = None
    expires_at: Optional[datetime] = None

    @field_validator('price', 'cny_price', mode='before')
    @classmethod
    def quantize_price_fields(cls, v):
        return _quantize_decimal(v, MONEY_QUANT)


class NAVHistory(BaseModel):
    """净值历史

    业务主键: (account, date)
    字段对照 CSV: 月份→date, 股票市值→stock_value, 现金结余→cash_value,
    账户净值→total_value, 股票仓位占比→stock_weight, 现金占比→cash_weight,
    总份额→shares, 净值→nav, 资金变动→fund_flow, 份额变动→share_change,
    当月净值涨幅→mtd_nav_change, 当年净值涨幅→ytd_nav_change,
    当期资产升值→pnl, 当月资产升值→mtd_pnl, 当年资产升值→ytd_pnl
    """
    record_id: Optional[str] = None
    date: date
    account: str

    # 市值分解
    total_value: float
    cash_value: Optional[float] = None
    stock_value: Optional[float] = None
    fund_value: Optional[float] = None

    # 区域分布
    cn_stock_value: Optional[float] = None
    us_stock_value: Optional[float] = None
    hk_stock_value: Optional[float] = None

    # 仓位占比
    stock_weight: Optional[float] = None
    cash_weight: Optional[float] = None

    # 份额与净值
    shares: Optional[float] = None
    nav: Optional[float] = None

    # 资金流动
    cash_flow: Optional[float] = None
    share_change: Optional[float] = None

    # 收益
    mtd_nav_change: Optional[float] = None
    ytd_nav_change: Optional[float] = None
    pnl: Optional[float] = None
    mtd_pnl: Optional[float] = None
    ytd_pnl: Optional[float] = None

    # 扩展计算数据（各年份明细等）
    details: Optional[Dict[str, Any]] = None
    # 精确 Decimal 汇总（仅用于 SQLite 精确持久化与域内计算，不改变兼容 float/JSON 契约）
    _exact_values: Dict[str, tuple[float, Decimal]] = PrivateAttr(default_factory=dict)

    @classmethod
    def _nav_field_quants(cls) -> Dict[str, Decimal]:
        return {
            'total_value': MONEY_QUANT,
            'cash_value': MONEY_QUANT,
            'stock_value': MONEY_QUANT,
            'fund_value': MONEY_QUANT,
            'cn_stock_value': MONEY_QUANT,
            'us_stock_value': MONEY_QUANT,
            'hk_stock_value': MONEY_QUANT,
            'shares': MONEY_QUANT,
            'cash_flow': MONEY_QUANT,
            'share_change': MONEY_QUANT,
            'pnl': MONEY_QUANT,
            'mtd_pnl': MONEY_QUANT,
            'ytd_pnl': MONEY_QUANT,
            'nav': NAV_QUANT,
            'mtd_nav_change': NAV_QUANT,
            'ytd_nav_change': NAV_QUANT,
            'stock_weight': WEIGHT_QUANT,
            'cash_weight': WEIGHT_QUANT,
        }

    @model_validator(mode='wrap')
    @classmethod
    def _capture_nav_exact_decimals(cls, data: Any, handler: Any):
        if isinstance(data, NAVHistory):
            instance = handler(data)
            instance._exact_values = dict(data._exact_values)
            return instance

        raw_map = data if isinstance(data, Mapping) else {}
        quants = cls._nav_field_quants()
        captured: Dict[str, Decimal] = {}
        for field_name, quant in quants.items():
            if field_name not in raw_map:
                continue
            raw_val = raw_map.get(field_name)
            if isinstance(raw_val, (Decimal, str, int)) and not isinstance(raw_val, bool):
                parsed = _parse_exact_decimal(raw_val)
                if parsed is not None:
                    captured[field_name] = parsed.quantize(quant, rounding=ROUND_HALF_UP)

        instance = handler(data)
        exact_store: Dict[str, tuple[float, Decimal]] = {}
        for field_name, exact_dec in captured.items():
            compat_val = getattr(instance, field_name, None)
            if compat_val is not None:
                exact_store[field_name] = (float(compat_val), exact_dec)
        instance._exact_values = exact_store
        return instance

    def __setattr__(self, name: str, value: Any) -> None:
        quants = self._nav_field_quants()
        if name in quants:
            quant = quants[name]
            if isinstance(value, (Decimal, str)) and not isinstance(value, bool):
                parsed = _parse_exact_decimal(value)
                if parsed is not None:
                    exact = parsed.quantize(quant, rounding=ROUND_HALF_UP)
                    compat = float(exact)
                    super().__setattr__(name, compat)
                    self._exact_values[name] = (compat, exact)
                    return
            super().__setattr__(name, value)
            self._exact_values.pop(name, None)
            return
        super().__setattr__(name, value)

    def model_copy(
        self,
        *,
        update: Optional[Mapping[str, Any]] = None,
        deep: bool = False,
    ) -> "NAVHistory":
        quants = self._nav_field_quants()
        update_dict = dict(update) if update else None
        updated_exact: Dict[str, Optional[Decimal]] = {}
        if update_dict is not None:
            for field_name, quant in quants.items():
                if field_name not in update_dict:
                    continue
                raw_val = update_dict[field_name]
                if raw_val is None:
                    updated_exact[field_name] = None
                elif isinstance(raw_val, (Decimal, str, int)) and not isinstance(raw_val, bool):
                    parsed = _parse_exact_decimal(raw_val)
                    if parsed is not None:
                        exact = parsed.quantize(quant, rounding=ROUND_HALF_UP)
                        update_dict[field_name] = float(exact)
                        updated_exact[field_name] = exact
                    else:
                        updated_exact[field_name] = None
                else:
                    updated_exact[field_name] = None
        copied = super().model_copy(update=update_dict, deep=deep)
        exact_store = dict(self._exact_values)
        for field_name, exact_dec in updated_exact.items():
            if exact_dec is None:
                exact_store.pop(field_name, None)
            else:
                compat_val = getattr(copied, field_name, None)
                if compat_val is not None:
                    exact_store[field_name] = (float(compat_val), exact_dec)
                else:
                    exact_store.pop(field_name, None)
        copied._exact_values = exact_store
        return copied

    def exact_decimal(self, field_name: str) -> Optional[Decimal]:
        """Return exact Decimal for a NAV field when preserved, else fall back to float value."""
        cur = getattr(self, field_name, None)
        if cur is None:
            return None
        stored = self._exact_values.get(field_name)
        if stored is not None and stored[0] == cur:
            return stored[1]
        return Decimal(str(cur))

    @field_validator(
        'total_value', 'cash_value', 'stock_value', 'fund_value',
        'cn_stock_value', 'us_stock_value', 'hk_stock_value',
        'shares', 'cash_flow', 'share_change', 'pnl', 'mtd_pnl', 'ytd_pnl',
        mode='before'
    )
    @classmethod
    def quantize_money_fields(cls, v):
        # keep None as None; do not manufacture 0
        if v is None:
            return None
        return _quantize_decimal(v, MONEY_QUANT)

    @field_validator('nav', 'mtd_nav_change', 'ytd_nav_change', mode='before')
    @classmethod
    def quantize_nav_fields(cls, v):
        return _quantize_decimal(v, NAV_QUANT)

    @field_validator('stock_weight', 'cash_weight', mode='before')
    @classmethod
    def quantize_weight_fields(cls, v):
        return _quantize_decimal(v, WEIGHT_QUANT)


class PortfolioValuation(BaseModel):
    """组合估值结果（运行时计算，不持久化）"""
    account: str

    # 总市值
    total_value_cny: float = 0.0

    # 分类市值
    cash_value_cny: float = 0.0
    stock_value_cny: float = 0.0
    fund_value_cny: float = 0.0
    option_value_cny: float = 0.0
    pending_asset_value_cny: float = 0.0

    # 市场分布
    cn_asset_value: float = 0.0
    us_asset_value: float = 0.0
    hk_asset_value: float = 0.0

    # 份额与净值
    shares: Optional[float] = None
    nav: Optional[float] = None

    # 持仓明细
    holdings: List[Holding] = Field(default_factory=list)

    # 本次估值实际观察到的报价证据；仅运行时返回，不持久化
    price_evidence: Dict[str, Dict[str, Any]] = Field(default_factory=dict)

    # Strict input snapshot provenance for the official NAV path.
    holdings_provenance: Optional[Dict[str, Any]] = None

    # 估值告警（如分类兜底、价格缺失、缓存回退等）
    warnings: List[str] = Field(default_factory=list)

    @field_validator(
        'total_value_cny', 'cash_value_cny', 'stock_value_cny', 'fund_value_cny', 'pending_asset_value_cny',
        'cn_asset_value', 'us_asset_value', 'hk_asset_value', 'shares',
        mode='before'
    )
    @classmethod
    def quantize_money_fields(cls, v):
        return _quantize_decimal(v, MONEY_QUANT)

    @field_validator('nav', mode='before')
    @classmethod
    def quantize_nav_field(cls, v):
        return _quantize_decimal(v, NAV_QUANT)

    @property
    def cash_ratio(self) -> float:
        return self.cash_value_cny / self.total_value_cny if self.total_value_cny > 0 else 0

    @property
    def stock_ratio(self) -> float:
        return self.stock_value_cny / self.total_value_cny if self.total_value_cny > 0 else 0

    @property
    def fund_ratio(self) -> float:
        return self.fund_value_cny / self.total_value_cny if self.total_value_cny > 0 else 0


# ========== 防重工具函数 ==========

def make_tx_dedup_key(tx: Transaction) -> str:
    """生成交易记录的防重指纹

    设计目标：
    - 允许“同一天同一笔资产多笔交易”。
    - 默认幂等仍成立：相同 request_id 视为同一笔请求；无 request_id 时，通过 dedup_key 抑制“完全重复提交”。

    规则：
    - 若调用方提供 request_id：dedup_key 基于 request_id（稳定、可重放、且天然区分多笔）。
    - 否则：dedup_key 基于 (account, tx_date, tx_type, asset_id, quantity, price, fee)。

    说明：
    - 这样同一天同一资产但不同数量/价格/手续费的多笔交易会自然区分。
    - 若需要区分“完全相同的两笔”（例如拆单但参数完全一致），应显式传入不同的 request_id。
    """
    if tx.request_id:
        raw = f"RID|{tx.account}|{tx.request_id}"
    else:
        raw = f"{tx.account}|{tx.tx_date}|{tx.tx_type.value}|{tx.asset_id}|{tx.quantity}|{tx.price}|{tx.fee}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def make_request_id(prefix: str = "tx") -> str:
    """生成一个可用于交易幂等性的 request_id。

    用途：当用户/上层调用未提供 request_id 时，Skill 可自动生成，
    使“同一天同一资产多笔交易”可写入，同时仍可避免无意的重复提交。

    说明：这里使用时间戳作为轻量唯一性来源（避免引入额外依赖）。
    """
    return f"{prefix}_{uuid.uuid4().hex}"


def make_cf_dedup_key(cf: CashFlow) -> str:
    """生成出入金记录的防重指纹

    基于 (account, broker, flow_date, flow_type, amount, currency) 生成 SHA256 前16位。
    同一天、同金额、同币种的出入金会生成相同的 key。
    """
    from src.domain.cash_flow_contracts import (
        expected_cash_flow_dedup_key_from_values,
    )

    return expected_cash_flow_dedup_key_from_values(
        flow_date=cf.flow_date,
        account=cf.account,
        broker=cf.broker,
        amount=cf.amount,
        currency=cf.currency,
        flow_type=cf.flow_type,
    )
