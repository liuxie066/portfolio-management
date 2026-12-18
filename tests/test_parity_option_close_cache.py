"""Offline historical option request counting through the complete L2 entry point."""
import copy
from collections import Counter
from datetime import UTC, date, datetime
import json

import pytest

from src.app import nav_valuation_evidence_service as evidence
from src.app.business_calendar_service import BusinessCalendarService
from src.app.futu_sync_evidence import FutuSyncEvidenceStore, FUTU_HOLDINGS_DIGEST_VERSION, futu_holdings_digest
from src.maintenance.sqlite_migration import import_feishu_to_sqlite, verify_l2_parity
from src.storage.sqlite.backup import backup_consistent_recovery, restore_consistent_recovery
from tests.test_om_v1_dual_backend_parity import (
    _seed_complete_parity_env, _FrozenPriceFetcher, _dedup,
    _strict_offline_guard,  # noqa: F401 -- activate network guard in this module
)

NOW = datetime(2026, 1, 17, 6, tzinfo=UTC)


class CountingCloses:
    def __init__(self, limit=60, mode='success'):
        self.batches = 0
        self.requests = Counter()
        self.throttles = 0
        self.limit = limit
        self.mode = mode

    def __call__(self, symbols, fact_date, **kwargs):
        self.batches += 1
        rows = {}
        for symbol in symbols:
            self.requests[symbol, fact_date.isoformat()] += 1
            if sum(self.requests.values()) > self.limit:
                self.throttles += 1
                raise RuntimeError('每30秒最多60次')
            if self.mode == 'failure' and symbol.endswith('200000'):
                raise RuntimeError('offline OpenD historical close failed')
            if self.mode == 'partial' and symbol.endswith('200000'):
                continue
            rows[symbol] = {'price': '3.4567', 'fact_date': fact_date.isoformat()}
        return rows


def seed_options(tmp_path, monkeypatch):
    data, effects, op, _, storage = _seed_complete_parity_env(tmp_path, monkeypatch)
    tables = storage.client.tables
    for rows in tables.values():
        for row in list(rows):
            if row['fields'].get('account') == 'hb':
                extra = copy.deepcopy(row)
                extra['record_id'] = 'sy_' + row['record_id']
                extra['fields']['account'] = 'sy'
                if 'flow_date' in extra['fields']:
                    f = extra['fields']
                    f['dedup_key'] = _dedup(f['flow_date'], 'sy', f['broker'], f['amount'], f['currency'])
                rows.append(extra)
    symbols = [f"{('US.AAPL' if i % 2 else 'HK.TCH')}260220C{200000 + i}" for i in range(26)]
    for account, codes in [('lx', symbols[:16]), ('sy', symbols[12:])]:
        for code in codes:
            tables['holdings'].append({'record_id': account + code.replace('.', '_'), 'fields': {
                'asset_id': code, 'asset_name': code, 'asset_type': 'option',
                'account': account, 'broker': 'IBKR', 'quantity': '1', 'avg_cost': '1.2345',
                'contract_multiplier': '100', 'currency': 'USD' if code.startswith('US.') else 'HKD',
                'updated_at': '2026/01/15',
            }})
    # Reconstruct storage so repository caches cannot retain the pre-option seed.
    from src.feishu_storage import FeishuStorage
    storage = FeishuStorage(client=storage.client)
    FutuSyncEvidenceStore(root=data / 'futu_sync_receipts').save('lx', 'options-seed', {
        'success': True, 'account': 'lx', 'sync_run_id': 'options-seed',
        'captured_at': '2026-01-17T06:00:00Z', 'synced_at_utc': '2026-01-17T06:00:00Z',
        'holdings_digest_version': FUTU_HOLDINGS_DIGEST_VERSION,
        'holdings_digest': futu_holdings_digest(storage.get_holdings(account='lx', include_empty=True)),
    })
    from src.app.cash_flow_effect_service import CashFlowEffectService
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    effects_store = CashFlowEffectStore(effects, data_dir=data)
    CashFlowEffectService(storage=storage, store=effects_store,
        calendar=BusinessCalendarService(holidays=())).scan(enqueue_receipts=False)
    for effect in effects_store.list_effects(latest_only=True):
        if effect['effect_kind'] == 'cash_flow' and effect['state'] != 'applied':
            effects_store.update_effect(effect['effect_id'], state='applied', event_type='options_seed')
    path = tmp_path / 'options.sqlite3'
    import_feishu_to_sqlite(target_path=path, feishu_storage=storage, dry_run=False, confirm=True,
                            data_dir=data, effects_db_path=effects)
    calendar = BusinessCalendarService(holidays=(), market_days=lambda day: dict.fromkeys(('CN', 'HK', 'US'), day.weekday() < 5))
    # Control the legacy clock as well, so the pre-fix run reaches the historical request entry.
    original_session = evidence.evaluate_option_market_session
    monkeypatch.setattr(evidence, 'evaluate_option_market_session', lambda market, nav_date, *, calendar, now_utc=None:
                        original_session(market, nav_date, calendar=calendar, now_utc=now_utc or NOW))
    monkeypatch.setattr(BusinessCalendarService, 'from_config', classmethod(lambda cls: calendar))
    return data, path, storage, calendar


def run_l2(data, path, storage, calendar):
    return verify_l2_parity(feishu_storage=storage, sqlite_path=path, accounts=['lx', 'sy', 'hb'],
        as_of_month='2026-01', price_fetcher=_FrozenPriceFetcher(), calendar=calendar, now_utc=NOW,
        data_dir=data, effects_db_path=data / 'cash_flow_effects.sqlite3', operation_db_path=data / 'pm_operation_state.sqlite3',
        existing_nav_date='2026-01-15', calculable_nav_date='2026-01-16')


def test_full_option_rounds_and_recovery(tmp_path, monkeypatch):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    counter = CountingCloses()
    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', counter)
    expected = None
    for round_number in (1, 2, 3):
        if round_number == 3:
            bundle = tmp_path / 'backup'
            assert backup_consistent_recovery(out_dir=bundle, data_dir=data, db_path=path,
                effects_db_path=data / 'cash_flow_effects.sqlite3', operation_db_path=data / 'pm_operation_state.sqlite3')['success']
            data = tmp_path / 'restored-empty'
            assert not data.exists()
            assert restore_consistent_recovery(from_dir=bundle, target_data_dir=data, verify_only=False, confirm=True)['success']
            path = data / 'portfolio.sqlite3'
        counter.limit = 26 * (round_number - 1) + 60
        result = run_l2(data, path, storage, calendar)
        print('COUNTS', json.dumps({'round': round_number, 'batches': counter.batches,
              'requests': sum(counter.requests.values()), 'unique': len(counter.requests), 'throttles': counter.throttles}))
        assert sum(counter.requests.values()) == 26 * round_number
        assert len(counter.requests) == 26
        assert set(counter.requests.values()) == {round_number}
        assert counter.throttles == 0
        assert result['ok'], json.dumps(result, default=str)
        assert result['verified_case_count'] == result['route_case_count'] == 25
        plans = result['nav_scenarios']
        assert plans['feishu'] == plans['sqlite']
        assert [r['status'] for r in plans['sqlite']['scenario_a_existing_final']['items']] == ['skipped_existing_nav'] * 3
        current = plans['sqlite']['scenario_b_calculable_day']
        assert [r['status'] for r in current['items']] == ['dry_run'] * 3
        assert all(r['snapshot_plan_digest'] for r in current['items'])
        if expected is None:
            expected = current
        assert current == expected


@pytest.mark.parametrize('mode', ['partial', 'failure'])
def test_missing_and_failed_batches_preserve_diagnostics(tmp_path, monkeypatch, mode):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    counter = CountingCloses(limit=10000, mode=mode)
    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', counter)
    result = run_l2(data, path, storage, calendar)
    assert not result['ok']
    diagnostics = result['nav_diagnostics']
    assert diagnostics['feishu'] == diagnostics['sqlite']
    rows = {row['account']: row for row in diagnostics['sqlite']['scenario_b']}
    assert rows['lx']['first_error_category'] == 'option_close_unavailable'
    assert rows['lx']['final_error_category'] == 'missing_snapshot_price'
    assert rows['lx']['missing_price_count'] == 16
    assert rows['hb']['status'] == rows['sy']['status'] == 'dry_run'
    if mode == 'partial':
        assert set(counter.requests.values()) == {1}
    else:
        # The original failed request stays frozen even after sy fills overlapping rows.
        assert counter.requests['HK.TCH260220C200000', '2026-01-16'] == 1


def test_cache_conditions_and_independent_copies():
    from src.maintenance.sqlite_migration import _FrozenParityOptionCloseFetcher
    calls = []

    def base(symbols, day, **kwargs):
        calls.append((tuple(symbols), day, kwargs))
        return {symbol: {'price': '2', 'nested': []} for symbol in symbols}

    frozen = _FrozenParityOptionCloseFetcher(base)
    day = date(2026, 1, 16)
    a = frozen(['US.A'], day, require_exact_code=True, extra={'a': 1, 'b': 2})
    a['US.A']['nested'].append('mutation')
    assert frozen(['US.A'], day, require_exact_code=True, extra={'b': 2, 'a': 1})['US.A']['nested'] == []
    frozen(['HK.A'], day, require_exact_code=True, extra={'a': 1, 'b': 2})
    frozen(['US.A'], date(2026, 1, 15), require_exact_code=True, extra={'a': 1, 'b': 2})
    frozen(['US.A'], day, require_exact_code=False, extra={'a': 1, 'b': 2})
    frozen(['US.A'], day, require_exact_code=True, extra={'a': 2, 'b': 2})
    assert len(calls) == 5


def test_single_and_batch_failures_replay_without_poisoning_other_symbols():
    from src.maintenance.sqlite_migration import _FrozenParityOptionCloseFetcher
    calls = []

    def base(symbols, day, **kwargs):
        calls.append(tuple(symbols))
        if 'US.BAD' in symbols:
            raise TimeoutError('original OpenD failure')
        return {symbol: {'price': 1} for symbol in symbols}

    frozen = _FrozenParityOptionCloseFetcher(base)
    day = date(2026, 1, 16)
    for symbols in (['US.BAD', 'US.B'], ['US.B', 'US.BAD']):
        with pytest.raises(TimeoutError, match='original OpenD failure'):
            frozen(symbols, day)
    assert calls == [('US.B', 'US.BAD')]
    assert frozen(['US.B'], day) == {'US.B': {'price': 1}}
    with pytest.raises(TimeoutError, match='original OpenD failure'):
        frozen(['US.BAD'], day)
    before = len(calls)
    with pytest.raises(TimeoutError, match='original OpenD failure'):
        frozen(['US.BAD', 'US.OTHER'], day)
    assert len(calls) == before
    assert frozen(['US.OTHER'], day) == {'US.OTHER': {'price': 1}}


@pytest.mark.parametrize('market,now,unknown', [
    ('US', datetime(2026, 1, 16, 18, tzinfo=UTC), False),
    ('HK', datetime(2026, 1, 16, 6, tzinfo=UTC), False),
    ('HK', NOW, True),
])
def test_frozen_prices_cannot_bypass_market_gate(market, now, unknown):
    from types import SimpleNamespace
    from src.maintenance.sqlite_migration import _FrozenParityOptionCloseFetcher
    calls = []
    frozen = _FrozenParityOptionCloseFetcher(lambda *a, **kw: calls.append(a))
    calendar = BusinessCalendarService(holidays=(), market_days=lambda day: dict.fromkeys(('CN', 'HK', 'US'), None if unknown else True))
    holding = SimpleNamespace(asset_id=market + '.TEST', currency='USD' if market == 'US' else 'HKD')
    with pytest.raises((ValueError, RuntimeError), match='calendar unavailable' if unknown else 'has not closed'):
        evidence.fetch_option_closes([holding], date(2026, 1, 16), {'USDCNY': 7.2, 'HKDCNY': .92},
            calendar=calendar, now_utc=now, close_fetcher=frozen)
    assert calls == []


def test_instance_defaults_explicit_overrides_and_live_default(tmp_path, monkeypatch):
    from src.portfolio import PortfolioManager
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    calls = []
    original = evidence.fetch_option_closes

    def recording(*args, **kwargs):
        calls.append(dict(kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(evidence, 'fetch_option_closes', recording)
    counter = CountingCloses(limit=10000)
    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', counter)
    live = PortfolioManager(storage, price_fetcher=_FrozenPriceFetcher())
    live.calculate_normalized_valuation('lx')
    live.calculate_normalized_valuation('lx')
    assert calls == [{}, {}]  # Default path forwards no new keyword at all.
    assert sum(counter.requests.values()) == 32
    frozen = PortfolioManager(storage, price_fetcher=_FrozenPriceFetcher(), option_calendar=calendar,
        option_close_now_utc=NOW, option_close_fetcher=counter)
    frozen.calculate_normalized_valuation('lx')
    assert calls[-1] == dict(calendar=calendar, now_utc=NOW, close_fetcher=counter)
    other_calendar = BusinessCalendarService(holidays=(), market_days=lambda day: dict.fromkeys(('CN', 'HK', 'US'), day.weekday() < 5))
    explicit = CountingCloses()
    other_now = datetime(2026, 1, 18, 6, tzinfo=UTC)
    frozen.calculate_normalized_valuation('lx', calendar=other_calendar,
        option_close_now_utc=other_now, option_close_fetcher=explicit)
    assert calls[-1] == dict(calendar=other_calendar, now_utc=other_now, close_fetcher=explicit)
    assert sum(explicit.requests.values()) == 16


def test_negative_option_price_and_stale_fx_still_refused(tmp_path, monkeypatch):
    from src.maintenance.sqlite_migration import _FrozenParityOptionCloseFetcher
    from src.portfolio import PortfolioManager
    _, _, storage, calendar = seed_options(tmp_path, monkeypatch)
    negative = _FrozenParityOptionCloseFetcher(lambda symbols, day, **kw: {s: {'price': '-1'} for s in symbols})
    with pytest.raises(ValueError, match='negative option close'):
        evidence.fetch_option_closes([h for h in storage.get_holdings(account='lx') if h.asset_type.value == 'option'], date(2026, 1, 16),
            {'USDCNY': 7.2, 'HKDCNY': .92}, calendar=calendar, now_utc=NOW, close_fetcher=negative)
    prices = _FrozenPriceFetcher()
    original = prices.fetch_exchange_rates_with_evidence
    prices.fetch_exchange_rates_with_evidence = lambda: (original()[0], dict(original()[1], is_stale=True))
    calls = CountingCloses()
    manager = PortfolioManager(storage, price_fetcher=prices, option_calendar=calendar,
        option_close_now_utc=NOW, option_close_fetcher=calls)
    result = manager.calculate_normalized_valuation('lx')
    assert calls.batches == 0
    assert any('stale option FX' in warning for warning in result.warnings)


@pytest.mark.parametrize('limit,expected_requests,expected_throttles', [(10000, 340, 0), (60, 79, 19)])
def test_uncached_control_exceeds_opend_budget(tmp_path, monkeypatch, limit, expected_requests, expected_throttles):
    """Keep a reproducible red-control workload alongside the cached green workload."""
    from src.maintenance import sqlite_migration
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    counter = CountingCloses(limit=limit)
    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', counter)
    monkeypatch.setattr(sqlite_migration, '_FrozenParityOptionCloseFetcher', lambda base: base or counter)
    result = run_l2(data, path, storage, calendar)
    assert counter.batches == 22
    assert sum(counter.requests.values()) == expected_requests
    assert len(counter.requests) == 26
    assert counter.throttles == expected_throttles
    assert result['ok'] is (limit > 60)


def test_transient_overlap_failure_is_frozen_for_original_request(tmp_path, monkeypatch):
    """A later successful account must not erase the first account's failed batch."""
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    counter = CountingCloses(limit=10000)
    batches = []
    failed = False

    def transient(symbols, fact_date, **kwargs):
        nonlocal failed
        batches.append(tuple(symbols))
        rows = counter(symbols, fact_date, **kwargs)
        if not failed and 'US.AAPL260220C200015' in symbols:
            failed = True
            raise TimeoutError('first overlapping batch failed')
        return rows

    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', transient)
    result = run_l2(data, path, storage, calendar)
    print('TRANSIENT', json.dumps({'batches': [len(b) for b in batches],
          'requests': sum(counter.requests.values()), 'verified_http': result['verified_case_count'],
          'diagnostics': result['nav_diagnostics']}, default=str))
    assert [len(batch) for batch in batches] == [16, 14]
    assert sum(counter.requests.values()) == 30
    assert result['verified_case_count'] == result['route_case_count'] == 25
    diagnostics = result['nav_diagnostics']
    assert diagnostics['feishu'] == diagnostics['sqlite']
    assert result['nav_scenarios']['feishu'] == result['nav_scenarios']['sqlite']
    rows = {row['account']: row for row in diagnostics['sqlite']['scenario_b']}
    assert rows['lx']['status'] == 'failed'
    assert rows['lx']['first_error_category'] == 'option_close_unavailable'
    assert rows['lx']['final_error_category'] == 'missing_snapshot_price'
    assert rows['lx']['missing_price_count'] == 16
    assert rows['sy']['status'] == rows['hb']['status'] == 'dry_run'
    assert not result['ok']


def test_original_request_retains_error_after_missing_batch_is_filled():
    from src.maintenance.sqlite_migration import _FrozenParityOptionCloseFetcher
    calls = []

    def base(symbols, day, **kwargs):
        calls.append(tuple(symbols))
        if len(calls) == 2:
            raise TimeoutError('original batch exception')
        return {symbol: {'price': '1'} for symbol in symbols}

    frozen = _FrozenParityOptionCloseFetcher(base)
    day = date(2026, 1, 16)
    frozen(['US.A'], day)
    # Original request includes a cached symbol, so its missing set is different.
    for _ in range(2):
        with pytest.raises(TimeoutError, match='original batch exception'):
            frozen(['US.A', 'US.B', 'US.C'], day)
    frozen(['US.B', 'US.C', 'US.UNRELATED'], day)
    assert frozen(['US.B'], day) == {'US.B': {'price': '1'}}
    with pytest.raises(TimeoutError, match='original batch exception'):
        frozen(['US.C', 'US.B', 'US.A'], day)
    assert len(calls) == 3


@pytest.fixture(autouse=True)
def _custom_deployment_nav_scope(nav_scope_config):
    nav_scope_config(['lx', 'hb', 'sy'])
