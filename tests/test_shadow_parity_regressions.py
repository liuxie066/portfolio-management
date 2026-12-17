"""Offline regression checks for shadow parity observation integrity."""
from src.maintenance.sqlite_migration import _FrozenParityPriceFetcher
from src.pricing.payload import normalize_price_payload


def test_frozen_quotes_preserve_mixed_observation_times():
    class Prices:
        def fetch_batch(self, codes, **kwargs):
            return {code: {'price': 1, 'fetched_at': f'2026-12-16T10:00:0{i}'}
                    for i, code in enumerate(codes)}
    quotes = _FrozenParityPriceFetcher(Prices()).fetch_batch(['A', 'B'])
    assert quotes['A']['fetched_at'] != quotes['B']['fetched_at']


def test_fresh_batch_scope_preserves_cache_and_explicit_time():
    from src.pricing.payload import batch_fetched_at_scope
    with batch_fetched_at_scope('2026-12-16T10:00:00'):
        assert normalize_price_payload({'price': 1})['fetched_at'] == '2026-12-16T10:00:00'
        assert normalize_price_payload({'price': 1, 'fetched_at': 'older'})['fetched_at'] == 'older'
        assert 'fetched_at' not in normalize_price_payload({'price': 1, 'is_from_cache': True})


def test_real_planner_fresh_subsources_share_one_observation():
    from types import SimpleNamespace
    from src.pricing.batch import BatchPricePlanner
    fetcher = SimpleNamespace(storage=None, use_cache=False, _fetch_exchange_rates=lambda: {'USDCNY': 7.2, 'HKDCNY': .9})
    quotes = BatchPricePlanner(fetcher).fetch_batch(['CNY-CASH', 'USD-CASH', 'HKD-CASH'])
    assert len(quotes) == 3
    assert len({quote['fetched_at'] for quote in quotes.values()}) == 1
