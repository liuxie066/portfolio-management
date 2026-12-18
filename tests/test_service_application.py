from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.domain.snapshot_contracts import (
    NormalizedValuationRow,
    NormalizedValuationSnapshot,
    SnapshotWriteAuthority,
)
from src.domain.holdings import RawHoldingRecord
from src.feishu_storage import FeishuStorage
from src.models import AssetClass, AssetType, Holding
from src.portfolio import PortfolioManager
from src.service import PortfolioService


class _CashFlowDatasetStub:
    def __init__(self, fingerprint: str):
        self.fingerprint = fingerprint

    def details(self):
        return {"financial_fingerprint": self.fingerprint}


def test_portfolio_service_generate_report_uses_direct_app_service():
    storage = SimpleNamespace(get_nav_history=Mock(return_value=[]))
    portfolio = SimpleNamespace(reporting_service=object())
    snapshot = _snapshot(total_value=150, cash_ratio=0.2, stock_ratio=0.7, fund_ratio=0.1)
    read_service = SimpleNamespace(
        build_snapshot=Mock(return_value=snapshot),
        get_distribution=Mock(return_value={"success": True, "by_type": [{"type": "stock", "value": 100.0, "ratio": 2 / 3}]}),
    )

    service = PortfolioService(
        storage=storage,
        portfolio=portfolio,
        read_service_factory=lambda **_kwargs: read_service,
    )

    assert service.health()["status"] == "ok"
    result = service.generate_report(account="alice", report_type="monthly", price_timeout=11)

    assert result["success"] is True
    assert result["report_type"] == "月报"
    assert result["snapshot_time"] == "2026-05-23T12:00:00"
    assert result["monthly_return"]["success"] is False
    read_service.build_snapshot.assert_called_once_with(price_timeout_seconds=11)
    read_service.get_distribution.assert_called_once_with(holdings_data=snapshot["holdings_data"])


def test_portfolio_service_list_accounts_uses_direct_account_service():
    from src.feishu_storage import FeishuStorage

    class FakeClient:
        def list_records(self, table, **_kwargs):
            records = {
                "transactions": [{"fields": {"account": "bob"}}],
                "cash_flow": [{"fields": {"account": [{"text": "carol"}]}}],
                "nav_history": [{"fields": {"account": {"value": "dave"}}}],
            }
            return records.get(table, [])

    def get_holdings(*, account=None, include_empty=False, **_kwargs):
        assert account is None
        assert include_empty is True
        return [
            SimpleNamespace(account="alice"),
            SimpleNamespace(account="bob"),
            SimpleNamespace(account=""),
        ]

    storage = FeishuStorage(client=FakeClient())
    storage.get_holdings = Mock(side_effect=get_holdings)
    storage._from_feishu_fields = lambda fields, _table: dict(fields)
    service = PortfolioService(storage=storage, default_account="default")

    result = service.list_accounts()

    assert result["success"] is True
    assert result["default_account"] == "default"
    assert result["accounts"] == ["alice", "bob", "carol", "dave", "default"]
    assert result["sources"]["holdings"] == ["alice", "bob"]
    assert result["sources"]["cash_flow"] == ["carol"]


def test_portfolio_service_multi_account_overview_uses_direct_account_service():
    snapshots = {
        "alice": _snapshot(total_value=100, cash_ratio=0.2, stock_ratio=0.7, fund_ratio=0.1),
        "bob": _snapshot(total_value=200, cash_ratio=0.5, stock_ratio=0.25, fund_ratio=0.25),
    }
    storage = SimpleNamespace(get_nav_history=Mock(return_value=[]))
    portfolio = SimpleNamespace(reporting_service=object())

    def read_service_factory(**kwargs):
        account = kwargs["account"]
        return SimpleNamespace(
            build_snapshot=Mock(return_value=snapshots[account]),
            get_distribution=Mock(return_value={"success": True, "by_type": []}),
        )

    service = PortfolioService(
        storage=storage,
        portfolio=portfolio,
        read_service_factory=read_service_factory,
        default_account="default",
    )

    result = service.multi_account_overview(
        accounts="alice,bob",
        price_timeout=5,
        include_details=True,
    )

    assert result["success"] is True
    assert result["status"] == "ok"
    assert result["default_account"] == "default"
    assert result["accounts"] == ["alice", "bob"]
    assert result["successful_count"] == 2
    assert result["summary"]["total_value"] == 300
    assert result["summary"]["cash_value"] == 120
    assert result["summary"]["stock_value"] == 120
    assert result["summary"]["fund_value"] == 60
    assert "report" in result["items"][0]
    assert storage.get_nav_history.call_args_list[0].args == ("alice",)
    assert storage.get_nav_history.call_args_list[1].args == ("bob",)


def test_portfolio_service_multi_account_overview_exposes_error_when_all_accounts_fail():
    service = PortfolioService(
        storage=SimpleNamespace(),
        portfolio=SimpleNamespace(reporting_service=object()),
        read_service_factory=lambda **_kwargs: SimpleNamespace(
            build_snapshot=Mock(side_effect=ValueError("missing holdings table"))
        ),
        default_account="default",
    )

    result = service.multi_account_overview(accounts="default")

    assert result["success"] is False
    assert result["status"] == "failed"
    assert result["error"] == "default: missing holdings table"
    assert result["errors"] == [{"account": "default", "error": "missing holdings table"}]


def test_portfolio_service_builds_one_multi_account_valuation_evidence_snapshot():
    read_services = {}
    storage = SimpleNamespace(
        get_holdings=Mock(side_effect=lambda *, account, deadline: []),
    )
    portfolio = SimpleNamespace(
        reporting_service=object(),
        fetch_price_snapshot=Mock(return_value=({}, [])),
    )

    def read_service_factory(**kwargs):
        account = kwargs["account"]
        service = SimpleNamespace(
            build_valuation_evidence=Mock(
                return_value={
                    "account": account,
                    "status": "complete",
                    "holdings": [
                        {
                            "account": account,
                            "code": f"{account}-CASH",
                            "asset_type": "cash",
                            "market_value_cny": 100,
                        }
                    ],
                    "quotes": [
                        {
                            "code": "NVDA",
                            "currency": "USD",
                            "price_native": 120,
                            "price_cny": 864,
                            "exchange_rate_to_cny": 7.2,
                        }
                    ],
                    "warnings": [],
                }
            )
        )
        read_services[account] = service
        return service

    service = PortfolioService(
        storage=storage,
        portfolio=portfolio,
        read_service_factory=read_service_factory,
    )
    service.list_accounts = Mock(
        return_value={"success": True, "accounts": ["lx", "sy"]}
    )

    result = service.get_valuation_evidence(
        accounts=["LX", "sy"],
        supplemental_codes=["NVDA", "NVDA"],
        price_timeout=8,
    )

    assert result["success"] is True
    assert result["status"] == "complete"
    assert result["scope"]["accounts"] == ["lx", "sy"]
    assert result["scope"]["supplemental_codes"] == ["NVDA"]
    assert len(result["holdings"]) == 2
    assert len(result["quotes"]) == 1
    assert result["snapshot"]["snapshot_id"].startswith("valuation-")
    assert result["snapshot"]["quote_pool"]["unique_requested"] == 0
    assert result["snapshot"]["deadline_seconds"] == 8
    assert result["snapshot"]["deadline_exceeded"] is False
    portfolio.fetch_price_snapshot.assert_called_once()
    assert storage.get_holdings.call_count == 2
    deadline = portfolio.fetch_price_snapshot.call_args.kwargs['deadline']
    assert service.list_accounts.call_args.kwargs['deadline'] == deadline
    assert all(call.kwargs['deadline'] == deadline for call in storage.get_holdings.call_args_list)
    for account in ("lx", "sy"):
        read_services[account].build_valuation_evidence.assert_called_once()
        assert (
            read_services[account]
            .build_valuation_evidence.call_args.kwargs["supplemental_codes"]
            == ["NVDA"]
        )
        assert (
            read_services[account]
            .build_valuation_evidence.call_args.kwargs["price_snapshot"]
            == {}
        )


def test_multi_account_valuation_fetches_one_shared_quote_snapshot():
    holdings_by_account = {
        "lx": [
            Holding(
                asset_id="BABA",
                asset_name="阿里巴巴",
                asset_type=AssetType.US_STOCK,
                account="lx",
                quantity=1,
                currency="USD",
                asset_class=AssetClass.US_ASSET,
            )
        ],
        "sy": [
            Holding(
                asset_id="FUTU",
                asset_name="富途",
                asset_type=AssetType.US_STOCK,
                account="sy",
                quantity=2,
                currency="USD",
                asset_class=AssetClass.US_ASSET,
            )
        ],
    }
    storage = Mock()
    storage.get_holdings.side_effect = (
        lambda *, account, deadline: holdings_by_account[account]
    )
    fetcher = Mock()
    fetcher.fetch_batch.return_value = {
        "BABA": {
            "price": 80,
            "cny_price": 580,
            "currency": "USD",
            "source": "sina_us",
        },
        "FUTU": {
            "price": 160,
            "cny_price": 1160,
            "currency": "USD",
            "source": "sina_us",
        },
        "SPY": {
            "price": 600,
            "cny_price": 4350,
            "currency": "USD",
            "source": "sina_us",
        },
    }
    portfolio = PortfolioManager(storage=storage, price_fetcher=fetcher)
    service = PortfolioService(storage=storage, portfolio=portfolio)
    service.list_accounts = Mock(
        return_value={"success": True, "accounts": ["lx", "sy"]}
    )

    started = time.monotonic()
    result = service.get_valuation_evidence(
        accounts=["lx", "sy"],
        supplemental_codes=["SPY"],
        price_timeout=1,
    )

    assert result["success"] is True
    assert result["status"] == "complete"
    assert [item["status"] for item in result["account_status"]] == [
        "complete",
        "complete",
    ]
    fetcher.fetch_batch.assert_called_once()
    assert fetcher.fetch_batch.call_args.args[0] == ["BABA", "FUTU", "SPY"]
    deadline = fetcher.fetch_batch.call_args.kwargs["deadline"]
    assert started < deadline <= started + 1.1
    assert storage.get_total_shares.call_count == 0
    assert {item["code"] for item in result["holdings"]} == {"BABA", "FUTU"}
    assert {item["code"] for item in result["quotes"]} == {
        "BABA",
        "FUTU",
        "SPY",
    }


def test_multi_account_valuation_returns_partial_at_shared_wall_clock_deadline():
    holdings_by_account = {
        account: [
            Holding(
                asset_id=code,
                asset_name=code,
                asset_type=AssetType.US_STOCK,
                account=account,
                quantity=1,
                currency="USD",
                asset_class=AssetClass.US_ASSET,
            )
        ]
        for account, code in (("lx", "BABA"), ("sy", "FUTU"))
    }
    storage = Mock()
    storage.get_holdings.side_effect = (
        lambda *, account, deadline: holdings_by_account[account]
    )
    fetcher = Mock()

    def exhaust_deadline(_codes, **kwargs):
        deadline = kwargs["deadline"]
        while time.monotonic() < deadline:
            time.sleep(0.001)
        return {}

    fetcher.fetch_batch.side_effect = exhaust_deadline
    portfolio = PortfolioManager(storage=storage, price_fetcher=fetcher)
    service = PortfolioService(storage=storage, portfolio=portfolio)
    service.list_accounts = Mock(
        return_value={"success": True, "accounts": ["lx", "sy"]}
    )

    started = time.monotonic()
    result = service.get_valuation_evidence(
        accounts=["lx", "sy"],
        price_timeout=0.05,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 0.2
    assert fetcher.fetch_batch.call_count == 1
    assert result["success"] is True
    assert result["status"] == "partial"
    assert result["snapshot"]["deadline_exceeded"] is True
    assert [item["status"] for item in result["account_status"]] == [
        "partial",
        "partial",
    ]
    assert len(result["holdings"]) == 2
    assert any("全局 deadline" in warning for warning in result["warnings"])


def test_multi_account_deadline_stops_loading_later_accounts_and_quote_work():
    first_holding = Holding(
        asset_id="BABA",
        asset_name="阿里巴巴",
        asset_type=AssetType.US_STOCK,
        account="lx",
        quantity=1,
        currency="USD",
        asset_class=AssetClass.US_ASSET,
    )
    storage = Mock()

    def slow_first_account(*, account, deadline):
        assert account == "lx"
        time.sleep(0.03)
        return [first_holding]

    storage.get_holdings.side_effect = slow_first_account
    fetcher = Mock()
    portfolio = PortfolioManager(storage=storage, price_fetcher=fetcher)
    service = PortfolioService(storage=storage, portfolio=portfolio)
    service.list_accounts = Mock(
        return_value={"success": True, "accounts": ["lx", "sy"]}
    )

    result = service.get_valuation_evidence(
        accounts=["lx", "sy"],
        price_timeout=0.02,
    )

    assert storage.get_holdings.call_count == 1
    fetcher.fetch_batch.assert_not_called()
    assert result["success"] is True
    assert result["status"] == "partial"
    assert [item["status"] for item in result["account_status"]] == [
        "deadline_exceeded",
        "deadline_exceeded",
    ]
    assert result["holdings"] == []
    assert any(
        "全局 deadline 前未读取账户持仓" in warning
        for warning in result["account_status"][1]["warnings"]
    )


def test_portfolio_service_rejects_unknown_valuation_evidence_account():
    service = PortfolioService(storage=SimpleNamespace())
    service.list_accounts = Mock(
        return_value={"success": True, "accounts": ["lx"]}
    )

    result = service.get_valuation_evidence(accounts=["sy"])

    assert result == {
        "success": False,
        "error_code": "INPUT_ERROR",
        "error": "unknown accounts: sy",
    }


def _raw_holding(holding, record_id):
    return RawHoldingRecord(record_id=record_id, raw_fields=holding.model_dump(mode="json", exclude_none=True), fetched_at=datetime.now(timezone.utc))


def _scoped_storage(records):
    if records:
        records = [replace(record, fetched_at=records[0].fetched_at) for record in records]
    def convert(selected):
        return [Holding(**{**record.raw_fields, "record_id": record.record_id}) for record in selected]
    return SimpleNamespace(get_raw_holdings=Mock(return_value=records), convert_raw_holdings=Mock(side_effect=convert))


def test_non_futu_valuation_uses_real_feishu_storage_facade(tmp_path):
    from src.local_cache import LocalHoldingsIndexCache, LocalPriceCache

    cash = Holding(asset_id="CNY-CASH", asset_name="Cash", asset_type=AssetType.CASH,
                   account="lx", broker="IBKR", quantity=100, currency="CNY", asset_class=AssetClass.CASH)
    client = Mock()
    client.list_records.return_value = [{"record_id": "cash", "fields": _raw_holding(cash, "cash").raw_fields}]
    index_file = tmp_path / "holdings_index.json"
    index = LocalHoldingsIndexCache(cache_file=index_file)
    index.upsert("legacy-key", {
        **_raw_holding(cash, "cash").raw_fields,
        "record_id": "cash",
        "validation_policy_version": "holdings-validation.v1",
    }, _flush=True)
    before = index_file.read_bytes()

    def storage_factory():
        storage = FeishuStorage(
            client=client,
            local_holdings_index_cache=index,
            local_price_cache=LocalPriceCache(cache_file=tmp_path / "price_cache.json"),
        )
        storage.get_holdings = Mock(side_effect=AssertionError("no holdings preload"))
        storage._flush_persistent_holdings_index = Mock(side_effect=AssertionError("no index write"))
        return storage

    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock())
    read_service = SimpleNamespace(build_valuation_evidence=Mock(return_value={
        "account": "lx", "status": "complete", "holdings": [{
            "account": "lx", "broker": "IBKR", "code": "CNY-CASH", "asset_type": "cash",
            "quantity": 100, "currency": "CNY", "market_value_cny": 100,
        }], "quotes": [{"code": "CNY-CASH", "currency": "CNY", "price_native": 1,
                       "price_cny": 1, "source": "fixed_identity"}], "warnings": [],
    }))
    service = PortfolioService(storage_factory=storage_factory, portfolio=portfolio,
                               read_service_factory=lambda **_kwargs: read_service)
    service.list_accounts = Mock(side_effect=AssertionError("no account discovery"))

    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")
    storage = service.storage

    assert result["account_status"][0]["status"] == "complete"
    assert result["scope"]["holding_counts"]["lx"]["included"] == 1
    assert [item.asset_id for item in read_service.build_valuation_evidence.call_args.kwargs["holdings"]] == ["CNY-CASH"]
    assert client.list_records.call_args.args == ("holdings",)
    assert client.list_records.call_args.kwargs["filter_str"] == 'CurrentValue.[account] = "lx"'
    service.list_accounts.assert_not_called()
    storage._flush_persistent_holdings_index.assert_not_called()
    assert index_file.read_bytes() == before


def test_non_futu_valuation_real_quote_path_keeps_expired_cache_file(tmp_path, monkeypatch):
    from datetime import timedelta

    from src.local_cache import LocalPriceCache
    from src.market_time import MarketTimeUtil
    from src.models import PriceCache
    from src.time_utils import bj_now_naive

    cache_file = tmp_path / "price_cache.json"
    price_cache = LocalPriceCache(cache_file=cache_file)
    price_cache.save(PriceCache(
        asset_id="000001", asset_type=AssetType.A_STOCK, price=10,
        cny_price=10, currency="CNY",
        expires_at=bj_now_naive() - timedelta(minutes=1),
    ), _flush=True)
    before = cache_file.read_bytes()
    stock = Holding(
        asset_id="000001", asset_name="Stock", asset_type=AssetType.A_STOCK,
        account="lx", broker="IBKR", quantity=2, currency="CNY",
        asset_class=AssetClass.CN_ASSET,
    )
    client = Mock()
    client.list_records.return_value = [{
        "record_id": "stock", "fields": _raw_holding(stock, "stock").raw_fields,
    }]
    storage = FeishuStorage(client=client, local_price_cache=price_cache)
    service = PortfolioService(storage=storage)
    monkeypatch.setattr(MarketTimeUtil, "is_cn_market_open", lambda: True)
    observed_at = datetime.now(timezone.utc).isoformat()
    with patch("src.pricing.batch.fetch_tencent_quotes_batch", return_value=({
        "000001": {
            "price": 11, "cny_price": 11, "currency": "CNY",
            "source": "tencent_batch", "fetched_at": observed_at,
            "time": observed_at,
        },
    }, [])):
        result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "complete"
    assert result["holdings"][0]["market_value_cny"] == 22
    assert cache_file.read_bytes() == before

    with patch("src.pricing.batch.fetch_tencent_quotes_batch", return_value=({}, ["000001"])), \
         patch("src.price_fetcher.PriceFetcher._fetch_realtime", return_value=None):
        unavailable = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")
    assert unavailable["status"] == "partial"
    assert cache_file.read_bytes() == before


def test_non_futu_empty_feishu_slice_is_valid_without_account_discovery():
    storage = _scoped_storage([])
    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock())
    read_service = SimpleNamespace(build_valuation_evidence=Mock(return_value={
        "account": "lx", "status": "complete", "holdings": [], "quotes": [], "warnings": [],
    }))
    service = PortfolioService(storage=storage, portfolio=portfolio,
                               read_service_factory=lambda **_kwargs: read_service)
    service.list_accounts = Mock(side_effect=AssertionError("no account discovery"))

    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "complete"
    assert result["scope"]["holding_counts"]["lx"]["source_rows"] == 0
    storage.get_raw_holdings.assert_called_once_with(
        account="lx", deadline=read_service.build_valuation_evidence.call_args.kwargs['deadline'],
    )
    portfolio.fetch_price_snapshot.assert_not_called()


def test_non_futu_valuation_filters_before_quote_and_preserves_scope():
    futu = Holding(asset_id="NVDA", asset_name="Nvidia", asset_type=AssetType.US_STOCK,
                   account="lx", broker="富途证券有限公司", quantity=1, currency="USD", asset_class=AssetClass.US_ASSET)
    external = Holding(asset_id="BANK", asset_name="Bank", asset_type=AssetType.US_STOCK,
                       account="lx", broker="IBKR", quantity=2, currency="USD", asset_class=AssetClass.US_ASSET)
    storage = _scoped_storage([_raw_holding(futu, "futu"), _raw_holding(external, "external")])
    quote = {"code": "BANK", "currency": "USD", "price_native": 10, "price_cny": 72,
             "exchange_rate_to_cny": 7.2, "source": "sina_us", "observed_at": datetime.now(timezone.utc).isoformat(),
             "is_stale": False}
    price = {"code": "BANK", "price": 10, "currency": "USD", "source": "sina_us",
             "fetched_at": datetime.now(timezone.utc).isoformat()}
    fx_service = SimpleNamespace(fetch_exchange_rates_with_evidence=Mock(return_value=(
        {"USDCNY": 7.2}, {"sources": {"USDCNY": "open_er_api"},
                          "observed_at_utc": datetime.now(timezone.utc).isoformat(),
                          "cache_status": "provider", "is_stale": False})))
    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock(return_value=({"BANK": price}, [])),
                                price_fetcher=SimpleNamespace(fx_service=fx_service))
    read_service = SimpleNamespace(build_valuation_evidence=Mock(return_value={
        "account": "lx", "status": "complete", "holdings": [{
            "account": "lx", "broker": "IBKR", "code": "BANK", "asset_type": "us_stock",
            "quantity": 2, "currency": "USD", "market_value_cny": 144,
        }], "quotes": [quote], "warnings": [],
    }))
    service = PortfolioService(storage=storage, portfolio=portfolio,
                               read_service_factory=lambda **_kwargs: read_service)
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    with patch("src.price_fetcher.PriceFetcher", return_value=SimpleNamespace(fx_service=fx_service)) as scoped:
        result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "complete"
    scoped.assert_called_once_with(storage=storage, cache_writes=False)
    assert result["freshness"]["trust_status"] == "trusted"
    assert result["freshness"]["dataset_ids"] == ["pm.holdings_feishu", "pm.prices", "pm.fx"]
    assert result["scope"]["holdings_scope"] == "non_futu"
    assert result["scope"]["holding_counts"]["lx"] == {
        "source_rows": 2, "included": 1, "zero_quantity": 0,
        "excluded_futu": 1, "excluded_unknown_broker": 0, "unsupported": 0,
    }
    assert result["scope"]["broker_inventory"]["lx"]["brokers"] == [
        {"broker": "IBKR", "classification": "non_futu", "row_count": 1},
        {"broker": "富途证券有限公司", "classification": "futu", "row_count": 1},
    ]
    assert [holding.asset_id for holding in portfolio.fetch_price_snapshot.call_args.kwargs["holdings"]] == ["BANK"]
    storage.get_raw_holdings.assert_called_once_with(
        account="lx", deadline=portfolio.fetch_price_snapshot.call_args.kwargs['deadline'],
    )
    assert fx_service.fetch_exchange_rates_with_evidence.call_args.kwargs['deadline'] == storage.get_raw_holdings.call_args.kwargs['deadline']
    assert [holding.asset_id for holding in read_service.build_valuation_evidence.call_args.kwargs["holdings"]] == ["BANK"]
    assert {row["code"] for row in result["holdings"]} == {"BANK"}
    assert {row["code"] for row in result["quotes"]} == {"BANK"}

    quote["is_stale"] = True
    with patch("src.price_fetcher.PriceFetcher", return_value=SimpleNamespace(fx_service=fx_service)):
        stale = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")
    assert stale["status"] == "partial"
    assert "INCLUDED_QUOTE_INVALID" in stale["freshness"]["reason_codes"]


def test_non_futu_zero_eligible_rows_are_complete_without_price_or_fx_quality():
    futu = Holding(asset_id="NVDA", asset_name="Nvidia", asset_type=AssetType.US_STOCK,
                   account="lx", broker="moomoo", quantity=1, currency="USD", asset_class=AssetClass.US_ASSET)
    storage = _scoped_storage([_raw_holding(futu, "futu")])
    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock())
    read_service = SimpleNamespace(build_valuation_evidence=Mock(return_value={
        "account": "lx", "status": "complete", "holdings": [], "quotes": [], "warnings": [],
    }))
    service = PortfolioService(storage=storage, portfolio=portfolio,
                               read_service_factory=lambda **_kwargs: read_service)
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "complete"
    assert result["freshness"]["status"] == "fresh"
    assert result["freshness"]["trust_status"] == "trusted"
    assert result["freshness"]["dataset_ids"] == ["pm.holdings_feishu"]
    assert result["freshness"]["reason_codes"] == []
    assert result["scope"]["holding_counts"]["lx"]["included"] == 0
    portfolio.fetch_price_snapshot.assert_not_called()


def test_non_futu_unknown_broker_is_partial():
    unknown = Holding(asset_id="CNY-CASH", asset_name="Cash", asset_type=AssetType.CASH,
                      account="lx", broker="unknown", quantity=100, currency="CNY", asset_class=AssetClass.CASH)
    storage = _scoped_storage([_raw_holding(unknown, "unknown")])
    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock())
    read_service = SimpleNamespace(build_valuation_evidence=Mock(return_value={
        "account": "lx", "status": "complete", "holdings": [], "quotes": [], "warnings": [],
    }))
    service = PortfolioService(storage=storage, portfolio=portfolio,
                               read_service_factory=lambda **_kwargs: read_service)
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "partial"
    assert result["holdings"] == []
    assert result["scope"]["holding_counts"]["lx"]["excluded_unknown_broker"] == 1
    assert result["scope"]["broker_inventory"]["lx"]["brokers"][0]["classification"] == "unknown"
    assert "SCOPED_ACCOUNT_PARTIAL" in result["freshness"]["reason_codes"]
    portfolio.fetch_price_snapshot.assert_not_called()


def test_non_futu_fresh_source_read_failure_cannot_be_complete():
    storage = SimpleNamespace(get_raw_holdings=Mock(side_effect=RuntimeError("Feishu unavailable")))
    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock())
    service = PortfolioService(storage=storage, portfolio=portfolio)
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "unavailable"
    assert result["holdings"] == []
    assert result["freshness"]["trust_status"] == "partial"
    assert "HOLDINGS_FRESH_READ_UNAVAILABLE" in result["freshness"]["reason_codes"]
    portfolio.fetch_price_snapshot.assert_not_called()


def test_non_futu_raw_slice_excludes_broken_futu_and_keeps_zero_rows():
    now = datetime.now(timezone.utc)
    broken_futu = RawHoldingRecord(
        record_id="futu", source="feishu", fetched_at=now,
        raw_fields={"account": "lx", "broker": "Moomoo US", "asset_id": "NVDA", "quantity": "broken"},
    )
    cash = Holding(asset_id="CNY-CASH", asset_name="Cash", asset_type=AssetType.CASH,
                   account="lx", broker="IBKR", quantity=100, currency="CNY", asset_class=AssetClass.CASH)
    zero = Holding(asset_id="ZERO", asset_name="Zero", asset_type=AssetType.US_STOCK,
                   account="lx", broker="IBKR", quantity=0, currency="USD", asset_class=AssetClass.US_ASSET)
    storage = _scoped_storage([broken_futu, _raw_holding(cash, "cash"), _raw_holding(zero, "zero")])
    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock(return_value=({}, [])))
    read_service = SimpleNamespace(build_valuation_evidence=Mock(return_value={
        "account": "lx", "status": "complete", "holdings": [{
            "account": "lx", "broker": "IBKR", "code": "CNY-CASH", "asset_type": "cash",
            "quantity": 100, "currency": "CNY", "market_value_cny": 100,
        }], "quotes": [{"code": "CNY-CASH", "currency": "CNY", "price_native": 1,
                       "price_cny": 1, "source": "fixed_identity"}], "warnings": [],
    }))
    service = PortfolioService(storage=storage, portfolio=portfolio,
                               read_service_factory=lambda **_kwargs: read_service)
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "complete"
    assert result["freshness"]["dataset_ids"] == ["pm.holdings_feishu"]
    assert result["scope"]["holding_counts"]["lx"] == {
        "source_rows": 3, "included": 1, "zero_quantity": 1,
        "excluded_futu": 1, "excluded_unknown_broker": 0, "unsupported": 0,
    }
    assert [row["broker"] for row in result["scope"]["broker_inventory"]["lx"]["brokers"]] == ["IBKR", "Moomoo US"]
    portfolio.fetch_price_snapshot.assert_not_called()
    assert result["holdings"][0]["record_updated_at"] == "unknown"
    assert len(result["account_status"][0]["source_rows"]) == 3


def test_non_futu_cross_account_raw_row_is_unavailable():
    wrong = Holding(asset_id="BANK", asset_name="Bank", asset_type=AssetType.US_STOCK,
                    account="sy", broker="IBKR", quantity=1, currency="USD", asset_class=AssetClass.US_ASSET)
    storage = _scoped_storage([_raw_holding(wrong, "wrong")])
    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock())
    service = PortfolioService(storage=storage, portfolio=portfolio)
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "unavailable"
    storage.convert_raw_holdings.assert_not_called()
    portfolio.fetch_price_snapshot.assert_not_called()


def test_non_futu_negative_holding_and_cache_market_time_quality():
    short = Holding(asset_id="BANK", asset_name="Bank", asset_type=AssetType.US_STOCK,
                    account="lx", broker="IBKR", quantity=-2, currency="CNY", asset_class=AssetClass.US_ASSET)
    storage = _scoped_storage([_raw_holding(short, "short")])
    price = {"code": "BANK", "price": 10, "cny_price": 10, "currency": "CNY",
             "source": "tencent_batch", "is_from_cache": True,
             "expires_at": datetime.now(timezone.utc).isoformat()}
    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock(return_value=({"BANK": price}, [])))
    quote = {"code": "BANK", "currency": "CNY", "price_native": 10, "price_cny": 10,
             "source": "tencent_batch", "is_from_cache": True}
    read_service = SimpleNamespace(build_valuation_evidence=Mock(return_value={
        "account": "lx", "status": "complete", "holdings": [{
            "account": "lx", "broker": "IBKR", "code": "BANK", "asset_type": "us_stock",
            "quantity": -2, "currency": "CNY", "market_value_cny": -20,
        }], "quotes": [quote], "warnings": [],
    }))
    service = PortfolioService(storage=storage, portfolio=portfolio,
                               read_service_factory=lambda **_kwargs: read_service)
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    from datetime import timedelta
    price["expires_at"] = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")
    assert result["status"] == "complete"
    assert result["quotes"][0]["market_as_of"] == "unknown"
    assert portfolio.fetch_price_snapshot.call_args.kwargs["holdings"][0].quantity == -2

    price["is_from_cache"] = False
    price["fetched_at"] = datetime.now(timezone.utc).isoformat()
    quote["is_from_cache"] = False
    price["time"] = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    stale_market = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")
    assert stale_market["status"] == "partial"
    assert "INCLUDED_MARKET_TIME_INVALID" in stale_market["freshness"]["reason_codes"]

    price.pop("time")
    price["is_from_cache"] = True
    price["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    quote["is_from_cache"] = True
    expired_cache = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")
    assert "INCLUDED_QUOTE_CACHE_INVALID" in expired_cache["freshness"]["reason_codes"]


def test_non_futu_foreign_fx_fallback_cannot_value_holding():
    foreign = Holding(asset_id="BANK", asset_name="Bank", asset_type=AssetType.US_STOCK,
                      account="lx", broker="IBKR", quantity=2, currency="USD", asset_class=AssetClass.US_ASSET)
    storage = _scoped_storage([_raw_holding(foreign, "foreign")])
    price = {"code": "BANK", "price": 10, "cny_price": 72, "currency": "USD",
             "source": "sina_us", "fetched_at": datetime.now(timezone.utc).isoformat()}
    fx = SimpleNamespace(fetch_exchange_rates_with_evidence=Mock(return_value=(
        {"USDCNY": 7.2}, {"sources": {"USDCNY": "open_er_api"},
                          "observed_at_utc": datetime.now(timezone.utc).isoformat(),
                          "cache_status": "stale_fallback", "is_stale": True})))
    portfolio = SimpleNamespace(reporting_service=object(), fetch_price_snapshot=Mock(return_value=({"BANK": price}, [])),
                                price_fetcher=SimpleNamespace(fx_service=fx))
    read_service = SimpleNamespace(build_valuation_evidence=Mock(return_value={
        "account": "lx", "status": "complete", "holdings": [{
            "account": "lx", "broker": "IBKR", "code": "BANK", "asset_type": "us_stock",
            "quantity": 2, "currency": "USD", "market_value_cny": None,
        }], "quotes": [{"code": "BANK", "currency": "USD", "price_native": 10,
                       "price_cny": None, "source": "sina_us"}], "warnings": [],
    }))
    service = PortfolioService(storage=storage, portfolio=portfolio,
                               read_service_factory=lambda **_kwargs: read_service)
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    with patch("src.price_fetcher.PriceFetcher", return_value=SimpleNamespace(fx_service=fx)):
        result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "partial"
    assert "INCLUDED_FX_MISSING" in result["freshness"]["reason_codes"]
    assert any(issue == {
        "account": "lx", "broker": "IBKR", "code": "BANK",
        "reason_code": "INCLUDED_FX_MISSING",
    } for issue in result["quality_issues"])
    assert portfolio.fetch_price_snapshot.call_args.kwargs["holdings"][0].asset_id == "BANK"
    assert read_service.build_valuation_evidence.call_args.kwargs["price_snapshot"]["BANK"]["cny_price"] is None


def test_non_futu_real_valuation_keeps_signed_cash_and_fx_provenance():
    cash = Holding(asset_id="USD-CASH", asset_name="USD cash", asset_type=AssetType.CASH,
                   account="lx", broker="IBKR", quantity=-10, currency="USD", asset_class=AssetClass.CASH)
    storage = _scoped_storage([_raw_holding(cash, "usd-cash")])
    quote = {"code": "USD-CASH", "price": 1, "cny_price": 6.9, "exchange_rate": 6.9,
             "currency": "USD", "source": "fixed", "fetched_at": datetime.now(timezone.utc).isoformat()}
    fx = SimpleNamespace(fetch_exchange_rates_with_evidence=Mock(return_value=(
        {"USDCNY": 7.2}, {"sources": {"USDCNY": "_fetch_from_open_er_api"},
                          "observed_at_utc": datetime.now(timezone.utc).isoformat(),
                          "cache_status": "provider", "is_stale": False})))
    fetcher = SimpleNamespace(fetch_batch=Mock(return_value={"USD-CASH": quote}), fx_service=fx)
    service = PortfolioService(storage=storage, portfolio=PortfolioManager(storage, price_fetcher=fetcher))
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    with patch("src.price_fetcher.PriceFetcher", return_value=fetcher):
        result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "complete"
    assert result["holdings"][0]["quantity"] == -10
    assert result["holdings"][0]["market_value_cny"] == -72
    assert result["quotes"][0]["exchange_rate_to_cny"] == 7.2
    assert result["quotes"][0]["fx_evidence"]["source"] == "_fetch_from_open_er_api"
    assert quote["cny_price"] == 6.9  # quoted fixture is not the scoped valuation copy


def test_non_futu_real_cny_cash_uses_identity_without_quote_service():
    cash = Holding(asset_id="CNY-CASH", asset_name="CNY cash", asset_type=AssetType.CASH,
                   account="lx", broker="IBKR", quantity=100, currency="CNY", asset_class=AssetClass.CASH)
    storage = _scoped_storage([_raw_holding(cash, "cny-cash")])
    fetcher = SimpleNamespace(fetch_batch=Mock(side_effect=AssertionError("unneeded quote")))
    service = PortfolioService(storage=storage, portfolio=PortfolioManager(storage, price_fetcher=fetcher))
    service.list_accounts = Mock(return_value={"success": True, "accounts": ["lx"]})

    result = service.get_valuation_evidence(accounts=["lx"], holdings_scope="non_futu")

    assert result["status"] == "complete"
    assert result["holdings"][0]["market_value_cny"] == 100
    assert result["quotes"][0]["source"] == "fixed_identity"
    assert result["quotes"][0]["market_as_of"] == "unknown"
    fetcher.fetch_batch.assert_not_called()


def test_portfolio_service_get_nav_uses_direct_storage_path():
    navs = [
        SimpleNamespace(
            date=date(2026, 5, 22),
            nav=1.1,
            shares=1000.0,
            total_value=1100.0,
            stock_value=800.0,
            cash_value=300.0,
            stock_weight=0.72,
            cash_weight=0.28,
            cash_flow=0.0,
            share_change=0.0,
            mtd_nav_change=0.02,
            ytd_nav_change=0.1,
            mtd_pnl=20.0,
            ytd_pnl=100.0,
            details=None,
        ),
        SimpleNamespace(
            date=date(2026, 5, 23),
            nav=1.2,
            shares=1000.0,
            total_value=1200.0,
            stock_value=900.0,
            cash_value=300.0,
            stock_weight=0.75,
            cash_weight=0.25,
            cash_flow=10.0,
            share_change=8.0,
            mtd_nav_change=0.03,
            ytd_nav_change=0.2,
            mtd_pnl=30.0,
            ytd_pnl=200.0,
            details={
                "nav_change_2026": 0.2,
                "appreciation_2026": 200.0,
                "cash_flow_2026": 10.0,
                "cumulative_nav_change": 0.2,
                "initial_value": 1000.0,
            },
        ),
    ]
    storage = SimpleNamespace(get_nav_history=Mock(return_value=navs))

    service = PortfolioService(storage=storage)

    result = service.get_nav(account="alice", days=7)

    assert result["success"] is True
    assert result["latest"]["date"] == "2026-05-23"
    assert result["latest"]["nav"] == 1.2
    assert result["latest"]["nav_change_2026"] == 0.2
    assert result["latest"]["cumulative_nav_change"] == 0.2
    assert result["latest"]["initial_value"] == 1000.0
    assert result["history"] == [
        {"date": "2026-05-22", "nav": 1.1, "share_change": 0.0},
        {"date": "2026-05-23", "nav": 1.2, "share_change": 8.0},
    ]
    storage.get_nav_history.assert_called_once_with("alice", days=7, fresh=True)


def test_portfolio_service_get_holdings_uses_direct_read_service():
    portfolio = SimpleNamespace(reporting_service=object())
    read_service = SimpleNamespace(
        get_holdings=Mock(return_value={"success": True, "holdings": [{"code": "AAPL"}]})
    )

    service = PortfolioService(
        storage=object(),
        portfolio=portfolio,
        read_service_factory=lambda **kwargs: read_service,
    )

    result = service.get_holdings(
        account="alice",
        include_cash=False,
        group_by_market=True,
        include_price=True,
    )

    assert result == {"success": True, "holdings": [{"code": "AAPL"}]}
    read_service.get_holdings.assert_called_once_with(
        include_cash=False,
        group_by_market=True,
        include_price=True,
    )


def test_portfolio_service_get_cash_uses_direct_cash_service():
    storage = SimpleNamespace(get_holdings=Mock(side_effect=AssertionError("stale cache")), get_holdings_fresh=Mock(return_value=[
        SimpleNamespace(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            quantity=100.0,
            currency="CNY",
        )
    ]))

    service = PortfolioService(storage=storage)

    result = service.get_cash(account="alice")

    assert result == {
        "success": True,
        "by_currency": {"CNY": 100.0},
        "items": [{"code": "CNY-CASH", "name": "人民币现金", "amount": 100.0, "currency": "CNY", "type": "cash"}],
        "count": 1,
    }
    storage.get_holdings_fresh.assert_called_once_with(account="alice", include_empty=False)
    storage.get_holdings.assert_not_called()

    storage.get_holdings_fresh.return_value[0].quantity = 80.0
    assert service.get_cash(account="alice")["by_currency"] == {"CNY": 80.0}

    storage.get_holdings_fresh.side_effect = RuntimeError("Feishu unavailable")
    failed = service.get_cash(account="alice")
    assert failed["success"] is False
    assert "by_currency" not in failed
    storage.get_holdings.assert_not_called()


def test_portfolio_service_record_nav_uses_direct_portfolio_path():
    normalized, valuation = _wiring_valuation(
        account="alice",
        cash_value=234.5,
        stock_value=1000.0,
        warnings=("price warning",),
    )
    snapshot = {
        "normalized_valuation": normalized,
        "valuation": valuation,
        "snapshot_time": "2026-05-23T12:00:00",
    }
    nav_record = SimpleNamespace(nav=1.2345, total_value=1234.5, shares=1000.0, details={})
    dataset = _CashFlowDatasetStub("service-record")
    portfolio = SimpleNamespace(
        reporting_service=object(),
        build_cash_flow_dataset=Mock(return_value=dataset),
        record_nav=Mock(return_value=nav_record),
    )
    read_service = SimpleNamespace(build_snapshot=Mock(return_value=snapshot))

    service = PortfolioService(
        storage=object(),
        portfolio=portfolio,
        read_service_factory=lambda **_kwargs: read_service,
    )

    result = service.record_nav(
        account="alice",
        price_timeout=8,
        dry_run=False,
        confirm=True,
        overwrite_existing=False,
        use_bulk_persist=True,
        run_id="run-nav-1",
    )

    assert result["success"] is True
    assert result["run_id"] == "run-nav-1"
    assert snapshot["run_id"] == "run-nav-1"
    assert result["nav"] == 1.2345
    assert result["snapshot_time"] == "2026-05-23T12:00:00"
    assert result["warnings"] == ["price warning"]
    read_service.build_snapshot.assert_called_once_with(price_timeout_seconds=8)
    portfolio.record_nav.assert_called_once()
    assert portfolio.record_nav.call_args.args[0] == "alice"
    assert portfolio.record_nav.call_args.kwargs["valuation"] is valuation
    assert portfolio.record_nav.call_args.kwargs["persist"] is True
    assert portfolio.record_nav.call_args.kwargs["dry_run"] is False
    assert portfolio.record_nav.call_args.kwargs["overwrite_existing"] is False
    assert portfolio.record_nav.call_args.kwargs["use_bulk_persist"] is True
    assert portfolio.record_nav.call_args.kwargs["run_id"] == "run-nav-1"
    assert portfolio.record_nav.call_args.kwargs["cash_flow_dataset"] is dataset
    assert portfolio.record_nav.call_args.kwargs["normalized_valuation"] is normalized
    authority = portfolio.record_nav.call_args.kwargs["snapshot_write_authority"]
    assert isinstance(authority, SnapshotWriteAuthority)
    assert authority.confirmed is True
    portfolio.build_cash_flow_dataset.assert_called_once_with(
        account="alice",
        nav_date=date.fromisoformat(result["date"]),
        run_id="run-nav-1",
    )


def test_portfolio_service_init_nav_history_uses_direct_app_service():
    normalized, valuation = _wiring_valuation(
        account="alice",
        cash_value=200.0,
        stock_value=800.0,
    )
    snapshot = {
        "normalized_valuation": normalized,
        "valuation": valuation,
        "snapshot_time": "2026-05-22T12:00:00",
    }
    nav_record = SimpleNamespace(
        nav=1.0,
        shares=1000.0,
        total_value=1000.0,
        cash_value=200.0,
        stock_value=800.0,
        fund_value=0.0,
        details={},
    )
    storage = SimpleNamespace(get_nav_history=Mock(return_value=[]))
    dataset = _CashFlowDatasetStub("service-init")
    portfolio = SimpleNamespace(
        reporting_service=object(),
        build_cash_flow_dataset=Mock(return_value=dataset),
        record_nav=Mock(return_value=nav_record),
    )
    read_service = SimpleNamespace(build_snapshot=Mock(return_value=snapshot))

    service = PortfolioService(
        storage=storage,
        portfolio=portfolio,
        read_service_factory=lambda **_kwargs: read_service,
    )

    result = service.init_nav_history(
        account="alice",
        date_str="2026-05-22",
        price_timeout=8,
        dry_run=False,
        confirm=True,
        use_bulk_persist=True,
    )

    assert result["success"] is True
    assert result["account"] == "alice"
    assert result["date"] == "2026-05-22"
    storage.get_nav_history.assert_called_once_with("alice", days=9999)
    read_service.build_snapshot.assert_called_once_with(price_timeout_seconds=8)
    portfolio.record_nav.assert_called_once()
    assert portfolio.record_nav.call_args.args[0] == "alice"
    assert portfolio.record_nav.call_args.kwargs["valuation"] is valuation
    assert portfolio.record_nav.call_args.kwargs["dry_run"] is False
    assert portfolio.record_nav.call_args.kwargs["overwrite_existing"] is False
    assert portfolio.record_nav.call_args.kwargs["use_bulk_persist"] is True
    assert portfolio.record_nav.call_args.kwargs["cash_flow_dataset"] is dataset
    assert portfolio.record_nav.call_args.kwargs["normalized_valuation"] is normalized
    authority = portfolio.record_nav.call_args.kwargs["snapshot_write_authority"]
    assert isinstance(authority, SnapshotWriteAuthority)
    assert authority.confirmed is True
    portfolio.build_cash_flow_dataset.assert_called_once()
    assert portfolio.build_cash_flow_dataset.call_args.kwargs["account"] == "alice"
    assert portfolio.build_cash_flow_dataset.call_args.kwargs["nav_date"] == date(2026, 5, 22)
    assert (
        portfolio.build_cash_flow_dataset.call_args.kwargs["run_id"]
        == result["run_id"]
    )


def test_portfolio_service_daily_report_bundle_reuses_one_snapshot():
    normalized, valuation = _wiring_valuation(
        account="alice",
        cash_value=30.0,
        stock_value=105.0,
        fund_value=15.0,
    )
    snapshot = _snapshot(total_value=150, cash_ratio=0.2, stock_ratio=0.7, fund_ratio=0.1)
    snapshot["normalized_valuation"] = normalized
    snapshot["valuation"] = valuation
    nav_record = SimpleNamespace(
        date=date(2026, 5, 23),
        nav=1.5,
        total_value=150.0,
        shares=100.0,
        stock_value=120.0,
        cash_value=30.0,
        stock_weight=0.8,
        cash_weight=0.2,
        cash_flow=0.0,
        share_change=0.0,
        pnl=3.0,
        mtd_nav_change=0.05,
        ytd_nav_change=0.12,
        mtd_pnl=5.0,
        ytd_pnl=12.0,
        details={"cagr_pct": 8.8},
    )
    latest_nav = SimpleNamespace(
        date=date(2026, 5, 23),
        nav=1.5,
        shares=100.0,
        total_value=150.0,
        stock_value=120.0,
        cash_value=30.0,
        stock_weight=0.8,
        cash_weight=0.2,
        cash_flow=0.0,
        share_change=0.0,
        mtd_nav_change=None,
        ytd_nav_change=None,
        mtd_pnl=None,
        ytd_pnl=None,
        details=None,
    )
    storage = SimpleNamespace(get_nav_history=Mock(side_effect=[[], [latest_nav]]))
    dataset = _CashFlowDatasetStub("service-daily")
    portfolio = SimpleNamespace(
        reporting_service=object(),
        build_cash_flow_dataset=Mock(return_value=dataset),
        record_nav=Mock(return_value=nav_record),
    )
    read_service = SimpleNamespace(
        build_snapshot=Mock(return_value=snapshot),
        get_distribution=Mock(return_value={"success": True, "total_value": 150.0, "by_type": []}),
    )

    service = PortfolioService(
        storage=storage,
        portfolio=portfolio,
        read_service_factory=lambda **_kwargs: read_service,
    )

    result = service.daily_report_bundle(
        account="alice",
        price_timeout=8,
        dry_run=False,
        confirm=True,
        overwrite_existing=False,
        use_bulk_persist=True,
        run_id="run-report-1",
    )

    assert result["success"] is True
    assert result["account"] == "alice"
    assert result["run_id"] == "run-report-1"
    assert result["snapshot"]["run_id"] == "run-report-1"
    assert result["nav_result"]["run_id"] == "run-report-1"
    assert result["report"]["run_id"] == "run-report-1"
    assert result["snapshot"] is snapshot
    assert result["nav_result"]["nav"] == 1.5
    assert result["distribution"]["total_value"] == 150.0
    assert result["report"]["report_type"] == "日报"
    assert result["report"]["date"] == "2026-05-23"
    assert result["report"]["nav"] == 1.5
    assert result["report"]["total_value"] == 150.0
    assert result["report"]["pnl"] == 3.0
    assert result["report"]["mtd_nav_change"] == 0.05
    assert result["report"]["cagr_pct"] == 8.8
    assert result["nav_snapshot"]["latest"]["nav"] == 1.5
    read_service.build_snapshot.assert_called_once_with(price_timeout_seconds=8)
    portfolio.record_nav.assert_called_once()
    assert portfolio.record_nav.call_args.args[0] == "alice"
    assert portfolio.record_nav.call_args.kwargs["valuation"] is valuation
    assert portfolio.record_nav.call_args.kwargs["dry_run"] is False
    assert portfolio.record_nav.call_args.kwargs["overwrite_existing"] is False
    assert portfolio.record_nav.call_args.kwargs["use_bulk_persist"] is True
    assert portfolio.record_nav.call_args.kwargs["run_id"] == "run-report-1"
    assert portfolio.record_nav.call_args.kwargs["cash_flow_dataset"] is dataset
    assert portfolio.record_nav.call_args.kwargs["normalized_valuation"] is normalized
    authority = portfolio.record_nav.call_args.kwargs["snapshot_write_authority"]
    assert isinstance(authority, SnapshotWriteAuthority)
    assert authority.confirmed is True
    portfolio.build_cash_flow_dataset.assert_called_once_with(
        account="alice",
        nav_date=date.fromisoformat(result["date"]),
        run_id="run-report-1",
    )
    read_service.get_distribution.assert_any_call(holdings_data=snapshot)


def test_portfolio_service_daily_report_bundle_returns_failure_payload_on_snapshot_error():
    read_service = SimpleNamespace(
        build_snapshot=Mock(side_effect=ValueError("missing holdings table"))
    )

    service = PortfolioService(
        storage=SimpleNamespace(),
        portfolio=SimpleNamespace(record_nav=Mock(), reporting_service=object()),
        read_service_factory=lambda **_kwargs: read_service,
    )

    result = service.daily_report_bundle(
        account="alice",
        dry_run=True,
        confirm=False,
        run_id="run-report-failure",
    )

    assert result["success"] is False
    assert result["error"] == "missing holdings table"
    assert result["account"] == "alice"
    assert result["run_id"] == "run-report-failure"
    assert result["dry_run"] is True
    assert result["confirm"] is False


def test_portfolio_service_get_distribution_uses_direct_read_service():
    portfolio = SimpleNamespace(reporting_service=object())
    read_service = SimpleNamespace(get_distribution=Mock(return_value={"success": True, "total_value": 10}))

    service = PortfolioService(
        storage=object(),
        portfolio=portfolio,
        read_service_factory=lambda **kwargs: read_service,
    )

    result = service.get_distribution(account="alice")

    assert result == {"success": True, "total_value": 10}
    read_service.get_distribution.assert_called_once_with()


def test_portfolio_service_get_distribution_merges_accounts_by_asset():
    portfolio = SimpleNamespace(reporting_service=object())
    read_services = []

    def read_service_factory(**kwargs):
        account = kwargs["account"]
        service = SimpleNamespace(
            build_snapshot=Mock(return_value={
                "holdings_data": {
                    "success": True,
                    "holdings": [
                        {"code": "AAPL", "name": "Apple", "normalized_type": "stock", "account": account, "broker": "futu", "currency": "USD", "quantity": 5, "market_value": 100.0},
                    ],
                    "total_value": 100.0,
                },
            }),
            get_asset_distribution=Mock(return_value={"success": True, "by_asset": []}),
        )
        read_services.append(service)
        return service

    service = PortfolioService(
        storage=object(),
        portfolio=portfolio,
        read_service_factory=read_service_factory,
    )

    result = service.get_distribution(accounts="alice,bob", by_asset=True, include_value=False)

    assert result["success"] is True
    assert result["accounts"] == ["alice", "bob"]
    # The service resolves the first account again for the final builder call.
    final_read_service = read_services[-1]
    final_read_service.get_asset_distribution.assert_called_once()
    passed_holdings_data = final_read_service.get_asset_distribution.call_args[0][0]
    assert passed_holdings_data["total_value"] == 200.0
    assert len(passed_holdings_data["holdings"]) == 2
    assert final_read_service.get_asset_distribution.call_args[1]["include_value"] is False


def test_portfolio_service_group_cash_implies_asset_distribution():
    read_service = SimpleNamespace(
        build_snapshot=Mock(return_value={
            "holdings_data": {
                "success": True,
                "holdings": [],
                "total_value": 0.0,
            },
        }),
        get_distribution=Mock(return_value={"success": True}),
        get_asset_distribution=Mock(return_value={"success": True, "by_asset": []}),
    )
    service = PortfolioService(
        storage=object(),
        portfolio=SimpleNamespace(reporting_service=object()),
        read_service_factory=lambda **_kwargs: read_service,
    )

    result = service.get_distribution(account="alice", group_cash=True)

    assert result["success"] is True
    assert result["accounts"] == ["alice"]
    read_service.get_distribution.assert_not_called()
    read_service.get_asset_distribution.assert_called_once()
    assert read_service.get_asset_distribution.call_args[1] == {
        "include_value": True,
        "group_cash": True,
    }


def test_portfolio_service_full_report_uses_direct_app_service():
    storage = SimpleNamespace(get_nav_history=Mock(return_value=[]))
    portfolio = SimpleNamespace(reporting_service=object())
    snapshot = _snapshot(total_value=150, cash_ratio=0.2, stock_ratio=0.7, fund_ratio=0.1)
    snapshot["holdings_data"]["holdings"] = [
        {
            "code": "AAPL",
            "name": "Apple",
            "quantity": 1,
            "type": "us_stock",
            "normalized_type": "stock",
            "broker": "futu",
            "currency": "USD",
            "market_value": 100.0,
        },
        {
            "code": "CNY-CASH",
            "name": "现金",
            "quantity": 50,
            "type": "cash",
            "normalized_type": "cash",
            "broker": "futu",
            "currency": "CNY",
            "market_value": 50.0,
        },
    ]
    read_service = SimpleNamespace(
        build_snapshot=Mock(return_value=snapshot),
        get_distribution=Mock(return_value={"success": True, "by_type": [{"type": "stock", "value": 100.0, "ratio": 2 / 3}]}),
    )

    service = PortfolioService(
        storage=storage,
        portfolio=portfolio,
        read_service_factory=lambda **_kwargs: read_service,
    )

    result = service.full_report(account="alice", price_timeout=12)

    assert result["success"] is True
    assert result["overview"] == {"total_value": 150, "cash_ratio": 0.2, "stock_ratio": 0.7, "fund_ratio": 0.1}
    assert result["distribution"] == [{"type": "stock", "value": 100.0, "ratio": 2 / 3}]
    assert [row["code"] for row in result["top_holdings"]] == ["AAPL", "CASH+MMF"]
    read_service.build_snapshot.assert_called_once_with(price_timeout_seconds=12)
    read_service.get_distribution.assert_called_once_with(holdings_data=snapshot["holdings_data"])
    storage.get_nav_history.assert_called_once_with("alice", days=9999)


def _wiring_valuation(
    *,
    account: str,
    cash_value: float,
    stock_value: float,
    fund_value: float = 0.0,
    warnings: tuple[str, ...] = (),
):
    rows = []
    specs = (
        (
            "CNY-CASH",
            "现金",
            AssetType.CASH,
            AssetClass.CASH,
            "cash",
            cash_value,
        ),
        (
            "TEST-EQUITY",
            "测试权益",
            AssetType.A_STOCK,
            AssetClass.CN_ASSET,
            "stock",
            stock_value,
        ),
        (
            "TEST-FUND",
            "测试基金",
            AssetType.FUND,
            AssetClass.CN_ASSET,
            "fund",
            fund_value,
        ),
    )
    for asset_id, name, asset_type, asset_class, normalized_type, value in specs:
        if value == 0:
            continue
        holding = Holding(
            asset_id=asset_id,
            asset_name=name,
            asset_type=asset_type,
            account=account,
            broker="测试券商",
            quantity=value,
            currency="CNY",
            asset_class=asset_class,
        )
        rows.append(
            NormalizedValuationRow.from_holding(
                holding,
                account=account,
                normalized_type=normalized_type,
                price=1,
                cny_price=1,
                source="test_fixture",
            )
        )
    normalized = NormalizedValuationSnapshot.build(
        account=account,
        rows=rows,
        shares=100,
        warnings=warnings,
        source="test_fixture",
        source_provenance={"fixture": "service_application"},
    )
    return normalized, normalized.to_portfolio_valuation()


def _snapshot(*, total_value: float, cash_ratio: float, stock_ratio: float, fund_ratio: float):
    cash_value = total_value * cash_ratio
    stock_value = total_value * stock_ratio
    fund_value = total_value * fund_ratio
    return {
        "snapshot_time": "2026-05-23T12:00:00",
        "valuation": SimpleNamespace(
            total_value_cny=total_value,
            cash_value_cny=cash_value,
            stock_value_cny=stock_value,
            fund_value_cny=fund_value,
            cn_asset_value=0.0,
            us_asset_value=stock_value,
            hk_asset_value=0.0,
        ),
        "holdings_data": {
            "success": True,
            "holdings": [],
            "count": 0,
            "total_value": total_value,
            "cash_value": cash_value,
            "stock_value": stock_value + fund_value,
            "cash_ratio": cash_ratio,
            "warnings": [],
        },
        "position_data": {
            "cash_ratio": cash_ratio,
            "stock_ratio": stock_ratio,
            "fund_ratio": fund_ratio,
        },
    }


def test_portfolio_service_sync_futu_holdings_uses_resolved_account(monkeypatch):
    calls = []
    lock_held = False

    class FakeSyncService:
        def __init__(self, storage):
            calls.append(("init", storage))

        def sync_portfolio(self, **kwargs):
            calls.append(("sync", kwargs))
            return {"success": True, **kwargs}

    class FakeReceiptService:
        def send(self, result):
            assert lock_held is False
            calls.append(("receipt", result))
            return {"success": True, "status": "sent"}

    @contextmanager
    def fake_process_lock(key):
        nonlocal lock_held
        calls.append(("lock-enter", key))
        lock_held = True
        try:
            yield
        finally:
            lock_held = False
            calls.append(("lock-exit", key))

    import src.app as app_module
    import src.process_lock as process_lock_module

    storage = object()
    monkeypatch.setattr(app_module, "FutuBalanceSyncService", FakeSyncService)
    monkeypatch.setattr(process_lock_module, "process_lock", fake_process_lock)
    result = PortfolioService(
        storage=storage,
        default_account="lx",
        futu_receipt_service=FakeReceiptService(),
    ).sync_futu_holdings(
        dry_run=False,
        confirm=True,
        allow_empty_stock_snapshot=True,
    )

    assert result["success"] is True
    assert result["receipt"] == {"success": True, "status": "sent"}
    assert calls[0] == ("lock-enter", "futu-full-sync:lx")
    assert calls[1] == ("init", storage)
    assert calls[2] == ("sync", {
        "account": "lx",
        "dry_run": False,
        "confirm": True,
        "allow_empty_stock_snapshot": True,
    })
    assert calls[3] == ("lock-exit", "futu-full-sync:lx")
    assert calls[4][0] == "receipt"
    assert calls[4][1]["account"] == "lx"
    assert "cash_effects" not in calls[4][1]


def test_portfolio_service_background_refresh_is_confirmed_silent_and_bounded(
    monkeypatch,
    caplog,
):
    sync = Mock(return_value={"success": True, "status": "written", "account": "lx"})

    class FakeSyncService:
        def __init__(self, _storage):
            pass

        sync_portfolio = sync

    receipt = Mock()
    import src.app as app_module

    monkeypatch.setattr(app_module, "FutuBalanceSyncService", FakeSyncService)
    with caplog.at_level(logging.INFO, logger="src.service.application"):
        result = PortfolioService(
            storage=object(),
            futu_receipt_service=receipt,
        ).refresh_futu_holdings(account="lx", request_id="stock-refresh:abc")

    assert result["status"] == "written"
    sync.assert_called_once_with(
        account="lx",
        dry_run=False,
        confirm=True,
        allow_empty_stock_snapshot=False,
    )
    receipt.send.assert_not_called()
    assert "pm_futu_refresh_completed account=lx request_id=stock-refresh:abc" in caplog.text


def test_portfolio_service_full_sync_failure_releases_lock(monkeypatch):
    calls = []

    class FakeSyncService:
        def __init__(self, _storage):
            pass

        def sync_portfolio(self, **_kwargs):
            calls.append("sync")
            raise RuntimeError("broker unavailable")

    @contextmanager
    def fake_process_lock(key):
        calls.append(("enter", key))
        try:
            yield
        finally:
            calls.append(("exit", key))

    import src.app as app_module
    import src.process_lock as process_lock_module

    monkeypatch.setattr(app_module, "FutuBalanceSyncService", FakeSyncService)
    monkeypatch.setattr(process_lock_module, "process_lock", fake_process_lock)
    result = PortfolioService(storage=object())._run_futu_holdings_sync(
        account="lx",
        dry_run=False,
    )

    assert result == {
        "success": False,
        "status": "failed",
        "account": "lx",
        "broker": "富途",
        "dry_run": False,
        "error": "broker unavailable",
    }
    assert calls == [
        ("enter", "futu-full-sync:lx"),
        "sync",
        ("exit", "futu-full-sync:lx"),
    ]


def test_portfolio_service_full_sync_lock_serializes_only_same_account(monkeypatch):
    account_locks: dict[str, threading.Lock] = {}

    @contextmanager
    def fake_process_lock(key):
        with account_locks.setdefault(key, threading.Lock()):
            yield

    import src.process_lock as process_lock_module

    monkeypatch.setattr(process_lock_module, "process_lock", fake_process_lock)

    def run_pair(accounts):
        entered = []
        first_entered = threading.Event()
        both_entered = threading.Event()
        release = threading.Event()
        entered_lock = threading.Lock()

        class FakeSyncService:
            def __init__(self, _storage):
                pass

            def sync_portfolio(self, **kwargs):
                with entered_lock:
                    entered.append(kwargs["account"])
                    first_entered.set()
                    if len(entered) == 2:
                        both_entered.set()
                release.wait(timeout=2)
                return {"success": True, **kwargs}

        import src.app as app_module

        monkeypatch.setattr(app_module, "FutuBalanceSyncService", FakeSyncService)
        threads = [
            threading.Thread(
                target=PortfolioService(storage=object())._run_futu_holdings_sync,
                kwargs={"account": account},
            )
            for account in accounts
        ]
        for thread in threads:
            thread.start()
        return threads, entered, first_entered, both_entered, release

    same_threads, same_entered, same_first, same_both, same_release = run_pair(("lx", "lx"))
    assert same_first.wait(timeout=2) is True
    assert same_both.wait(timeout=0.1) is False
    assert same_entered == ["lx"]
    same_release.set()
    for thread in same_threads:
        thread.join(timeout=2)
        assert thread.is_alive() is False

    different_threads, different_entered, _, different_both, different_release = run_pair(("lx", "sy"))
    assert different_both.wait(timeout=2) is True
    assert set(different_entered) == {"lx", "sy"}
    different_release.set()
    for thread in different_threads:
        thread.join(timeout=2)
        assert thread.is_alive() is False


def test_portfolio_service_receipt_failure_does_not_change_sync_success(monkeypatch):
    class FakeSyncService:
        def __init__(self, storage):
            self.storage = storage

        def sync_portfolio(self, **kwargs):
            return {"success": True, **kwargs}

    class FailedReceiptService:
        def send(self, result):
            return {"success": False, "status": "failed", "error": "send failed"}

    import src.app as app_module

    monkeypatch.setattr(app_module, "FutuBalanceSyncService", FakeSyncService)
    result = PortfolioService(
        storage=object(),
        default_account="lx",
        futu_receipt_service=FailedReceiptService(),
    ).sync_futu_holdings(dry_run=False, confirm=True)

    assert result["success"] is True
    assert result["receipt"]["success"] is False


def test_portfolio_service_daily_nav_job_sends_one_receipt(monkeypatch, tmp_path, nav_scope_config):
    nav_scope_config(['lx', 'hb', 'sy'])
    calls = []

    class FakeDailyNavJobService:
        def __init__(self, **kwargs):
            calls.append(("init", kwargs))

        def run(self, **kwargs):
            calls.append(("run", kwargs))
            return {
                "success": True,
                "status": "completed",
                "date": "2026-07-17",
                "items": [],
            }

    class FakeReceiptService:
        def send(self, result):
            calls.append(("receipt", dict(result)))
            return {"success": True, "status": "sent"}

    import src.app as app_module
    from src.app.operation_state_store import OperationStateStore

    monkeypatch.setattr(app_module, "DailyNavJobService", FakeDailyNavJobService)
    result = PortfolioService(
        storage=object(),
        portfolio=SimpleNamespace(reporting_service=object()),
        default_account="lx",
        nav_receipt_service=FakeReceiptService(),
        operation_state_store=OperationStateStore(tmp_path / "operations.sqlite3"),
    ).daily_nav_job(
        accounts="lx,hb,sy",
        dry_run=False,
        confirm=True,
        run_id="run-nav-receipt",
    )

    assert result["success"] is True
    assert result["receipt"] == {
        "success": True,
        "status": "sent",
        "receipt_key": "nav:run-nav-receipt",
    }
    assert calls[1][0] == "run"
    assert calls[1][1]["accounts"] == "lx,hb,sy"
    assert calls[2][0] == "receipt"
    assert calls[2][1]["dry_run"] is False
    assert calls[2][1]["confirm"] is True


def test_portfolio_service_nav_receipt_failure_does_not_change_job_success(
    monkeypatch,
    tmp_path,
):
    class FakeDailyNavJobService:
        def __init__(self, **_kwargs):
            pass

        def run(self, **_kwargs):
            return {"success": True, "status": "completed", "items": []}

    class FailedReceiptService:
        def send(self, _result):
            return {"success": False, "status": "failed", "error": "send failed"}

    import src.app as app_module
    from src.app.operation_state_store import OperationStateStore

    monkeypatch.setattr(app_module, "DailyNavJobService", FakeDailyNavJobService)
    result = PortfolioService(
        storage=object(),
        portfolio=SimpleNamespace(reporting_service=object()),
        default_account="lx",
        nav_receipt_service=FailedReceiptService(),
        operation_state_store=OperationStateStore(tmp_path / "operations.sqlite3"),
    ).daily_nav_job(dry_run=False, confirm=True)

    assert result["success"] is True
    assert result["receipt"]["success"] is False


def test_portfolio_service_converts_job_exception_and_sends_failure_receipt(
    monkeypatch,
    tmp_path,
):
    sent = []

    class FailingDailyNavJobService:
        def __init__(self, **_kwargs):
            raise RuntimeError("job construction failed")

    class ReceiptService:
        def send(self, payload):
            sent.append(dict(payload))
            return {"success": True, "status": "sent", "message_id": "msg_fail"}

    import src.app as app_module
    from src.app.operation_state_store import OperationStateStore

    monkeypatch.setattr(app_module, "DailyNavJobService", FailingDailyNavJobService)
    result = PortfolioService(
        storage=object(),
        portfolio=SimpleNamespace(reporting_service=object()),
        default_account="lx",
        nav_receipt_service=ReceiptService(),
        operation_state_store=OperationStateStore(tmp_path / "operations.sqlite3"),
    ).daily_nav_job(
        nav_date="2026-07-27",
        accounts="lx,sy",
        dry_run=False,
        confirm=True,
        run_id="run-failed",
    )

    assert result["success"] is False
    assert result["failure"]["stage"] == "daily_nav_job"
    assert result["receipt"]["status"] == "sent"
    assert sent[0]["error"] == "job construction failed"


def test_portfolio_service_does_not_resend_when_outbox_mark_is_unknown(
    monkeypatch,
    tmp_path,
):
    sent = []

    class FakeDailyNavJobService:
        def __init__(self, **_kwargs):
            pass

        def run(self, **_kwargs):
            return {"success": False, "status": "failed", "items": []}

    class ReceiptService:
        def send(self, payload):
            sent.append(dict(payload))
            return {"success": True, "status": "sent", "message_id": "msg_once"}

    from src.app.operation_state_store import OperationStateStore

    class MarkFailingStore(OperationStateStore):
        def mark_nav_receipt(self, *_args, **_kwargs):
            raise OSError("disk unavailable after send")

    import src.app as app_module

    monkeypatch.setattr(app_module, "DailyNavJobService", FakeDailyNavJobService)
    result = PortfolioService(
        storage=object(),
        portfolio=SimpleNamespace(reporting_service=object()),
        default_account="lx",
        nav_receipt_service=ReceiptService(),
        operation_state_store=MarkFailingStore(tmp_path / "operations.sqlite3"),
    ).daily_nav_job(
        dry_run=False,
        confirm=True,
        run_id="run-mark-unknown",
    )

    assert len(sent) == 1
    assert result["receipt"]["status"] == "unknown"
    assert result["receipt"]["immediate_retry_suppressed"] is True
    assert result["receipt"]["receipt_key"] == "nav:run-mark-unknown"


def test_portfolio_service_get_capital_facts_uses_capital_facts_service(monkeypatch):
    calls = []

    class FakeCapitalFactsService:
        def __init__(self, **kwargs):
            calls.append(("init", kwargs))

        def get(self, **kwargs):
            calls.append(("get", kwargs))
            return {"success": True, "status": "unavailable", "reason": "target_month_nav_missing"}

    import src.app as app_module

    monkeypatch.setattr(app_module, "CapitalFactsService", FakeCapitalFactsService)
    storage = object()
    result = PortfolioService(storage=storage, default_account="lx").get_capital_facts(
        period="mtd",
        as_of_month="2026-06",
    )

    assert result == {"success": True, "status": "unavailable", "reason": "target_month_nav_missing"}
    assert calls == [
        ("init", {"storage": storage}),
        ("get", {"account": "lx", "period": "mtd", "as_of_month": "2026-06"}),
    ]


def test_portfolio_service_get_capital_facts_reports_system_failure(monkeypatch):
    class FailedCapitalFactsService:
        def __init__(self, **_kwargs):
            pass

        def get(self, **_kwargs):
            raise RuntimeError("storage unavailable")

    import src.app as app_module

    monkeypatch.setattr(app_module, "CapitalFactsService", FailedCapitalFactsService)
    result = PortfolioService(storage=object(), default_account="lx").get_capital_facts(
        period="mtd",
        as_of_month="2026-06",
    )

    assert result == {
        "success": False,
        "status": "failed",
        "error": "storage unavailable",
    }
