from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from src.app.account_nav_recorder_service import AccountNavRecorderService


@pytest.mark.parametrize('market,hour,minute', [('US', 21, 15), ('HK', 8, 30)])
def test_option_cutoff_is_strict_and_injectable(market, hour, minute):
    from src.app.nav_valuation_evidence_service import evaluate_option_market_session
    calendar = SimpleNamespace(explain=lambda day: {'reason': 'business_day', 'markets': {market: True}})
    now = datetime(2026, 12, 16, hour, minute, tzinfo=UTC)
    result = evaluate_option_market_session(market, date(2026, 12, 16), calendar=calendar, now_utc=now)
    assert not result['eligible']
    assert result['reason'] == 'option_market_session_not_closed'
    result = evaluate_option_market_session(market, date(2026, 12, 16), calendar=calendar, now_utc=now.replace(second=1))
    assert result['eligible']


def test_nav_failure_retains_first_option_error_without_leaking_to_diagnostic():
    valuation = SimpleNamespace(warnings=['期权收盘价获取失败: option market session has not closed: US 2026-12-16'])
    snapshot = {'valuation': valuation, 'normalized_valuation': SimpleNamespace(rows=[SimpleNamespace(is_priced=False)])}
    def fail(**kwargs):
        raise ValueError('missing snapshot price: PRIVATE-CONTRACT')
    recorder = AccountNavRecorderService(account='test', storage=None, portfolio=SimpleNamespace(build_cash_flow_dataset=fail), read_service=None)
    result = recorder.record(nav_date='2026-12-16', snapshot=snapshot)
    assert result['stage'] == 'cash_flow_dataset'
    assert result['failure']['first_error_category'] == 'option_market_session_not_closed'
    assert result['failure']['first_error_market'] == 'US'
    assert result['failure']['missing_price_count'] == 1
    assert result['failure']['final_error_category'] == 'missing_snapshot_price'


@pytest.mark.parametrize('mode', ['closed', 'unclosed', 'missing'])
@pytest.mark.parametrize('market,currency,hour,minute', [('US', 'USD', 21, 16), ('HK', 'HKD', 8, 31)])
def test_default_daily_runner_transmits_option_injections_to_fetcher(market, currency, hour, minute, mode):
    from src.app.daily_nav_job_service import DailyNavJobService
    from src.app.portfolio_read_service import PortfolioReadService
    from src.app.valuation_service import ValuationService
    from src.models import Holding, AssetType
    from src.portfolio import PortfolioManager

    holding = Holding(account='test', broker='broker', asset_id=f'{market}.TEST', asset_name='test', currency=currency, quantity=1, asset_type=AssetType.OPTION, contract_multiplier=100)
    storage = SimpleNamespace(get_holdings=lambda **kw: [holding], get_total_shares=lambda account: 1)
    prices = SimpleNamespace(fx_service=SimpleNamespace(fetch_exchange_rates_with_evidence=lambda: ({f'{currency}CNY': 1}, {'is_stale': False})))
    portfolio = PortfolioManager.__new__(PortfolioManager)
    portfolio.price_fetcher = prices
    portfolio.reporting_service = None
    portfolio.valuation_service = ValuationService(portfolio, storage, prices)
    # All price inputs are injected; this test must never use an external provider.
    portfolio.valuation_service.fetch_price_snapshot = lambda **kw: ({}, [])
    portfolio.build_cash_flow_dataset = lambda **kw: (_ for _ in ()).throw(ValueError('stop after snapshot'))
    calls = []
    def closes(symbols, fact_date, **kwargs):
        calls.append((symbols, fact_date, kwargs))
        if mode == 'missing':
            raise ValueError('option close unavailable: PRIVATE-CONTRACT')
        return {holding.asset_id: {'price': '2'}}
    calendar = SimpleNamespace(explain=lambda day: {'reason': 'business_day', 'markets': {market: True}})
    class DatedReadService(PortfolioReadService):
        def build_snapshot(self, **kwargs):
            return super().build_snapshot(option_nav_date=date(2026, 12, 16), **kwargs)
    service = DailyNavJobService(storage=storage, portfolio=portfolio, calendar=calendar,
        option_close_now_utc=datetime(2026, 12, 16, hour, minute - (1 if mode == 'unclosed' else 0), tzinfo=UTC),
        option_close_fetcher=closes, holdings_preflight=SimpleNamespace(),
        read_service_factory=lambda **kw: DatedReadService(**kw))
    runner = service._account_runner('test')
    # Disable only the unrelated holdings gate; the entire NAV valuation path is real.
    runner.holdings_preflight = None
    result = runner.run(nav_date='2026-12-16')
    assert calls == ([] if mode == 'unclosed' else [([holding.asset_id], date(2026, 12, 16), {'require_exact_code': True})])
    assert result['failure']['missing_price_count'] == (0 if mode == 'closed' else 1), result.get('error')
    if mode == 'unclosed':
        assert result['failure']['first_error_category'] == 'option_market_session_not_closed'
    elif mode == 'missing':
        assert result['failure']['first_error_category'] == 'option_close_unavailable'
    assert result['stage'] == 'cash_flow_dataset'
