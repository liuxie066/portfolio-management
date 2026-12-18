"""Exact cost adoption and final transaction proof, using synthetic data only."""
from dataclasses import asdict
from decimal import Decimal
import math
import sqlite3
from types import SimpleNamespace

import pytest

from test_sqlite_storage_contract import _make_sqlite_storage
from test_futu_sync_evidence import _Provider, _fx
from src.app.futu_balance_sync_service import FutuBalanceSyncService, FutuPortfolioSnapshot, FutuOpenApiBalanceProvider
from src.app.futu_sync_evidence import FutuSyncEvidenceStore, futu_holdings_digest
from src.app.futu_sync_reconciler import FutuSyncReconciler
from src.models import Holding


def _setup(tmp_path, *, kind='DRVT', market='HK', cost=None, activity=None, backend='sqlite', account='lx'):
    if backend == 'sqlite':
        storage = _make_sqlite_storage(tmp_path)
    else:
        from test_shadow_cost_precision_regression import MemoryFeishu
        from src.feishu_storage import FeishuStorage
        storage = FeishuStorage(client=MemoryFeishu())
    currency = 'HKD' if market == 'HK' else 'USD'
    option = kind in {'DRVT', 'OPTION'}
    code = f'{market}.SYNTH128'
    row = dict(code=code, stock_name='Synthetic', qty=2.0,
               average_cost=cost if cost is not None else math.nextafter(1.25, math.inf),
               currency=currency, position_side='LONG', today_buy_qty=0.0, today_sell_qty=0.0,
               today_buy_val=0.0, today_sell_val=0.0, today_trd_val=0.0)
    row.update(activity or {})
    position = FutuOpenApiBalanceProvider(acc_id=123)._position_snapshot(
        row, kind, contract_multiplier=500 if option else None)
    holding = Holding(asset_id=position.asset_id, asset_name='Synthetic',
                      asset_type='option' if option else ('exchange_fund' if kind == 'ETF' else ('hk_stock' if market == 'HK' else 'us_stock')),
                      account=account, broker='富途', quantity=Decimal('2'), avg_cost=Decimal('1.25'),
                      contract_multiplier=position.contract_multiplier, currency=currency)
    storage.upsert_holdings_bulk([holding], mode='replace')
    payload = asdict(_Provider().fetch_balances())
    payload.update(mmf=20, pending_asset=7, pending_asset_currency='CNH',
                   account_assets=dict(currency='CNH',cash=236,fund_assets=20,market_val=10,pending_asset=7,total_assets=273))
    snapshot = FutuPortfolioSnapshot(**payload, positions=(position,), complete_option_markets=frozenset({market}))
    store = FutuSyncEvidenceStore(tmp_path / 'receipts')
    service = FutuBalanceSyncService(storage, SimpleNamespace(fetch_portfolio=lambda: snapshot),
        fx_loader=_fx, evidence_store=store, reconciler=FutuSyncReconciler(storage, wait=lambda _: None))
    return storage, service, snapshot, store


def test_source_one_step_cost_is_adopted_once_before_diff(tmp_path):
    storage, service, snapshot, store = _setup(tmp_path)
    original_hash = service._snapshot_payload_sha256(snapshot)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'], result
    assert result['summary']['unchanged'] == 1
    assert snapshot.positions[0].exact_average_cost == Decimal('1.2500000000000002')
    assert result['source_metadata']['payload_sha256'] == original_hash
    assert storage.get_holding_fresh(snapshot.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.25')
    assert store.latest('lx')['cost_basis_decisions'][0]['adopted_cost'] == '1.25'


def test_sqlite_final_cost_mismatch_rolls_back(tmp_path):
    storage, service, snapshot, store = _setup(tmp_path, cost=1.251)
    before = storage.get_write_seq()
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute("CREATE TRIGGER corrupt AFTER UPDATE OF avg_cost ON holdings BEGIN UPDATE holdings SET avg_cost='1.249' WHERE record_id=NEW.record_id; END")
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] is False
    assert result['positions_transaction_rolled_back'] is True
    assert result['partial_write_possible'] is False
    assert storage.get_write_seq() == before
    assert storage.get_holding_fresh(snapshot.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.25')


def test_new_digest_binds_cost(tmp_path):
    storage, service, snapshot, store = _setup(tmp_path, cost=1.251)
    old = storage.get_holdings_fresh(account='lx')
    changed = [Holding(**{**old[0].model_dump(), 'avg_cost': Decimal('1.251')})]
    assert futu_holdings_digest(old) != futu_holdings_digest(changed)


@pytest.mark.parametrize('backend', ['feishu', 'sqlite'])
@pytest.mark.parametrize('account', ['lx', 'sy'])
@pytest.mark.parametrize('kind,market', [('DRVT','HK'),('OPTION','US'),('STOCK','HK'),('STOCK','US'),('ETF','HK'),('ETF','US')])
@pytest.mark.parametrize('direction', [-math.inf, math.inf])
def test_both_backends_source_decision_and_idempotence(tmp_path, backend, account, kind, market, direction):
    cost = math.nextafter(1.25, direction)
    storage, service, source, store = _setup(tmp_path, kind=kind, market=market, cost=cost,
                                            backend=backend, account=account)
    before = service._snapshot_payload_sha256(source)
    for _ in range(2):
        result = service.sync_portfolio(account=account, dry_run=False, confirm=True)
        assert result['success'], result
        assert result['summary']['unchanged'] == 1 and not result['summary']['updated']
        assert result['source_metadata']['payload_sha256'] == before
        assert result['cost_basis_exception_count'] == 1
        assert storage.get_holding_fresh(source.positions[0].asset_id, account, '富途').exact_avg_cost == Decimal('1.25')
        assert str(cost) not in str(result)
        assert store.latest(account)['cost_basis_decisions'][0]['observed_cost'] == str(cost)


@pytest.mark.parametrize('key', ['today_buy_qty','today_sell_qty','today_buy_val','today_sell_val','today_trd_val'])
@pytest.mark.parametrize('value', [1.0, -1.0, None, 'N/A', True, float('nan'), '0,0', '1e-9999'])
def test_any_nonzero_invalid_or_missing_activity_keeps_exact_path(tmp_path, key, value):
    storage, service, source, store = _setup(tmp_path, activity={key: value})
    resolved = service._resolve_position_costs(source, account='lx', broker='富途')
    assert resolved.positions[0] is source.positions[0]
    assert not resolved.cost_basis_decisions


@pytest.mark.parametrize('key', ['today_buy_qty','today_sell_qty','today_buy_val','today_sell_val','today_trd_val'])
def test_each_activity_column_is_required(tmp_path, key):
    storage, service, source, store = _setup(tmp_path)
    del source.positions[0].trade_activity[key]
    assert not service._resolve_position_costs(source, account='lx', broker='富途').cost_basis_decisions


@pytest.mark.parametrize('cost', [Decimal('1.2500000000000002'), '1.2500000000000002',
    math.nextafter(math.nextafter(1.25, math.inf), math.inf),
    math.nextafter(math.nextafter(1.25, -math.inf), -math.inf), 1.251, 1.25])
def test_non_native_and_real_changes_not_adopted(tmp_path, cost):
    storage, service, source, store = _setup(tmp_path, cost=cost)
    assert not service._resolve_position_costs(source, account='lx', broker='富途').cost_basis_decisions


@pytest.mark.parametrize('change', ['quantity','multiplier','currency','type','missing','known_adjustment','implicit_currency','wrong_code','wrong_broker','source'])
def test_source_identity_and_activity_guards(tmp_path, change):
    storage, service, source, store = _setup(tmp_path)
    row = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    position = source.positions[0]
    if change in {'quantity','multiplier','currency','type'}:
        updates = dict(quantity=3) if change=='quantity' else dict(contract_multiplier=100) if change=='multiplier' else dict(currency='USD') if change=='currency' else dict(asset_type='hk_stock')
        with sqlite3.connect(storage.db_path) as conn:
            for field_name, value in updates.items():
                conn.execute(f'UPDATE holdings SET {field_name}=?', (value,))
    elif change == 'missing':
        with sqlite3.connect(storage.db_path) as conn:
            conn.execute('DELETE FROM holdings')
    elif change == 'known_adjustment':
        object.__setattr__(position, 'known_cost_adjustment', True)
    elif change == 'implicit_currency':
        object.__setattr__(position, 'currency_explicit', False)
    elif change == 'wrong_code':
        object.__setattr__(position, 'raw_code', 'HK.OTHER')
    elif change == 'source':
        object.__setattr__(source, 'source', 'other')
    resolved = service._resolve_position_costs(source, account='lx', broker='other' if change=='wrong_broker' else '富途')
    assert not getattr(resolved, 'cost_basis_decisions', ())


@pytest.mark.parametrize('old', ['1.250000001', '123456789.12345678'])
def test_unrepresentable_or_over_scale_old_cost_not_adopted(tmp_path, old):
    from src.app.futu_cost_basis import can_adopt_cost
    storage, service, source, store = _setup(tmp_path)
    current = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    current.avg_cost = Decimal(old)
    assert not can_adopt_cost(source.positions[0], current, account='lx', broker='富途', descriptor=(current.asset_type,current.currency,None))


@pytest.mark.parametrize('kind,market', [('DRVT','HK'), ('OPTION','US')])
def test_signed_short_and_zero_boundary(tmp_path, kind, market):
    storage, service, source, store = _setup(tmp_path, kind=kind, market=market)
    row = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    row.quantity = Decimal('-2')
    storage.upsert_holdings_bulk([row], mode='replace')
    object.__setattr__(source.positions[0], 'position_side', 'SHORT')
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'], result
    assert result['cost_basis_exception_count'] == 1
    assert result['reconciliation']['datasets']['pm.cost_basis']['status'] == 'trusted'
    assert result['reconciliation']['datasets']['pm.holdings_quantity']['status'] == 'trusted'


def test_negative_new_cost_below_zero_is_never_noise(tmp_path):
    storage, service, source, store = _setup(tmp_path, cost=math.nextafter(0.0, -math.inf))
    row = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    row.avg_cost = Decimal('0')
    storage.upsert_holdings_bulk([row], mode='replace')
    assert not service._resolve_position_costs(source, account='lx', broker='富途').cost_basis_decisions


@pytest.mark.parametrize('field,bad', [('avg_cost','1.249'), ('avg_cost',repr(math.nextafter(1.251, math.inf))),
    ('quantity','3'),('contract_multiplier','100'),('asset_id','OTHER'),('record_id','other_record')])
def test_late_row_trigger_cannot_change_earlier_target(tmp_path, field, bad):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    primary = source.positions[0].asset_id
    base = storage.get_holding_fresh(primary, 'lx', '富途')
    later = Holding(**{**base.model_dump(), 'record_id':None,'asset_id':'ZZ_LAST','avg_cost':Decimal('1.25')})
    storage.upsert_holdings_bulk([later], mode='replace')
    seq = storage.get_write_seq()
    with sqlite3.connect(storage.db_path) as conn:
        before = conn.execute('SELECT * FROM holdings ORDER BY record_id').fetchall()
        conn.execute(f"CREATE TRIGGER corrupt_previous AFTER UPDATE ON holdings WHEN NEW.asset_id='ZZ_LAST' BEGIN UPDATE holdings SET {field}='{bad}' WHERE asset_id='{primary}'; END")
    requested = [Holding(**{**base.model_dump(),'avg_cost':Decimal('1.251')}),
                 Holding(**{**later.model_dump(),'avg_cost':Decimal('1.251')})]
    with pytest.raises(Exception) as caught:
        storage.upsert_holdings_bulk(requested, mode='replace')
    assert caught.value.holdings_batch_rolled_back is True
    assert storage.get_write_seq() == seq
    with sqlite3.connect(storage.db_path) as conn:
        assert conn.execute('SELECT * FROM holdings ORDER BY record_id').fetchall() == before


def test_after_commit_cost_failure_is_not_reported_as_rollback(tmp_path, monkeypatch):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    original = storage.get_holdings_fresh
    calls = 0
    def changed_after_commit(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET avg_cost='1.249'")
        return original(**kwargs)
    monkeypatch.setattr(storage, 'get_holdings_fresh', changed_after_commit)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] is False
    assert result['partial_write_possible'] is True
    assert not result.get('positions_transaction_rolled_back')
    assert result['reconciliation']['datasets']['pm.cost_basis']['status'] == 'untrusted'
    assert store.latest('lx')['success'] is False


@pytest.mark.parametrize('backend', ['feishu', 'sqlite'])
@pytest.mark.parametrize('account', ['lx','sy'])
@pytest.mark.parametrize('count', [1,7])
@pytest.mark.parametrize('kind,market,side', [
    ('DRVT','HK','LONG'),('DRVT','HK','SHORT'),('OPTION','US','LONG'),('OPTION','US','SHORT'),
    ('STOCK','HK','LONG'),('STOCK','US','LONG'),('ETF','HK','LONG'),('ETF','US','LONG')])
def test_real_provider_entry_morning_seven_evening_one(tmp_path, monkeypatch, backend, account, count, kind, market, side):
    storage, service, _, store = _setup(tmp_path, backend=backend, account=account, kind=kind, market=market)
    option = kind in {'DRVT','OPTION'}
    primary = f'{market}.SYNTH128'
    zeros = dict(today_buy_qty=0.0,today_sell_qty=0.0,today_buy_val=0.0,today_sell_val=0.0,today_trd_val=0.0)
    rows = [dict(code=primary,stock_name='Synthetic',qty=2.0,average_cost=math.nextafter(1.25, math.inf),
                 currency='HKD' if market=='HK' else 'USD',position_side=side,**zeros)]
    kinds = {primary:kind}
    if side == 'SHORT':
        current = storage.get_holding_fresh(primary, account, '富途')
        current.quantity = Decimal('-2')
        storage.upsert_holdings_bulk([current], mode='replace')
    for i in range(count-1):
        code = f'US.EXTRA{i}'
        kinds[code] = 'STOCK'
        rows.append(dict(code=code,stock_name='Synthetic',qty=2.0,
                         average_cost=float(Decimal('1.251')+Decimal(i)/1000),currency='USD',position_side='LONG',**zeros))
        storage.upsert_holdings_bulk([Holding(asset_id=f'EXTRA{i}',asset_name='Synthetic',asset_type='us_stock',
            account=account,broker='富途',currency='USD',quantity=2,avg_cost=Decimal('1.25'))],mode='replace')
    class Trade:
        def get_acc_list(self):
            return 0,[dict(acc_id=123,trd_env='REAL')]
        def accinfo_query(self, **kwargs):
            return 0,[dict(currency='CNH',cn_cash=100,us_cash=20,hk_cash=-10,cash=236,
                           fund_assets=20,market_val=10,pending_asset=7,total_assets=273)]
        def position_list_query(self, **kwargs):
            assert kwargs['refresh_cache'] is True
            return 0,rows
        def close(self):
            pass
    class Quote:
        def get_stock_basicinfo(self, *, code_list, **kwargs):
            return 0,[dict(code=code,stock_type=kinds[code]) for code in code_list]
        def get_market_snapshot(self, codes):
            return 0,[dict(code=code,option_contract_multiplier=500) for code in codes]
        def close(self):
            pass
    sdk = SimpleNamespace(RET_OK=0, OpenSecTradeContext=lambda **kwargs:Trade(),
        OpenQuoteContext=lambda **kwargs:Quote(),TrdEnv=SimpleNamespace(REAL='REAL'),
        Currency=SimpleNamespace(CNH='CNH',NONE='NONE'),TrdMarket=SimpleNamespace(US='US'),
        Market=SimpleNamespace(HK='HK',US='US'),SecurityType=SimpleNamespace(NONE='NONE'))
    provider = FutuOpenApiBalanceProvider(acc_id=123,trd_market='US',verify_account=True)
    monkeypatch.setattr(provider, '_import_sdk', lambda:sdk)
    service.provider = provider
    for attempt in range(2):
        result = service.sync_portfolio(account=account,dry_run=False,confirm=True)
        assert result['success'],result
        assert result['cost_basis_exception_count'] == 1
        assert result['summary']['updated'] == (count-1 if attempt==0 else 0)
        assert result['summary']['quantity_changed'] == 0
        assert store.latest(account)['cost_basis_decisions'][0]['adopted_cost']=='1.25'
        assert all(result['stages'][stage]['status']=='succeeded'
                   for stage in ('positions','securities_cash','fund_mmf','pending_asset'))
        assert result['reconciliation']['datasets']['pm.cost_basis']['status']=='trusted'
        actual = storage.get_holding_fresh(primary if option else 'SYNTH128',account,'富途')
        assert actual.exact_avg_cost == Decimal('1.25')
        assert actual.exact_quantity == Decimal('-2' if side=='SHORT' else '2')


def test_adopted_unchanged_row_still_requires_exact_readback(tmp_path, monkeypatch):
    storage, service, source, store = _setup(tmp_path)
    original = storage.get_holdings_fresh
    calls = 0
    def drift(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET avg_cost='1.2500000000000002'")
        return original(**kwargs)
    monkeypatch.setattr(storage,'get_holdings_fresh',drift)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert result['success'] is False
    assert result['reconciliation']['datasets']['pm.cost_basis']['status']=='untrusted'
    assert not result.get('positions_transaction_rolled_back')
    assert result['partial_write_possible']
    assert store.latest('lx')['cost_basis_decisions'][0]['adopted_cost']=='1.25'


def test_receipt_failure_after_commit_retains_partial_write_warning(tmp_path, monkeypatch):
    storage,service,source,store=_setup(tmp_path,cost=1.251)
    def fail(*args,**kwargs):
        raise OSError('synthetic receipt write failure')
    monkeypatch.setattr(store,'save',fail)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert result['success'] is False
    assert result['receipt_persisted'] is False
    assert result['partial_write_possible'] is True
    assert not result.get('positions_transaction_rolled_back')
    assert storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途').exact_avg_cost==Decimal('1.251')


def test_history_versions_do_not_become_cost_proof(tmp_path):
    from src.app.futu_sync_evidence import futu_holdings_digest_matches, futu_holdings_digest_legacy_v1, futu_holdings_digest_legacy_v2
    storage,service,source,store=_setup(tmp_path)
    rows=storage.get_holdings_fresh(account='lx')
    for version,digest in [(None,futu_holdings_digest_legacy_v1(rows)),
                           (None,futu_holdings_digest_legacy_v2(rows)),
                           ('pm.futu_holdings_digest.v2',futu_holdings_digest_legacy_v2(rows))]:
        receipt=dict(holdings_digest=digest)
        if version:
            receipt['holdings_digest_version']=version
        assert futu_holdings_digest_matches(receipt,rows)
        assert not futu_holdings_digest_matches(receipt,rows,require_cost_proof=True)
    assert not futu_holdings_digest_matches(dict(holdings_digest=futu_holdings_digest(rows),holdings_digest_version='unknown'),rows)


@pytest.mark.parametrize('direction', [-math.inf, math.inf])
def test_power_of_two_step_sizes(tmp_path,direction):
    storage,service,source,store=_setup(tmp_path,cost=math.nextafter(2.0,direction))
    row=storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途')
    row.avg_cost=Decimal('2.0000000000')
    storage.upsert_holdings_bulk([row],mode='replace')
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert result['success'] and result['cost_basis_exception_count']==1


def test_source_hash_is_independent_of_adoption(tmp_path):
    storage,service,source,store=_setup(tmp_path)
    digest=service._snapshot_payload_sha256(source)
    chosen=service._resolve_position_costs(source,account='lx',broker='富途')
    assert chosen.cost_basis_decisions
    row=storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途')
    row.avg_cost=Decimal('1.25000001')
    storage.upsert_holdings_bulk([row],mode='replace')
    exact=service._resolve_position_costs(source,account='lx',broker='富途')
    assert not exact.cost_basis_decisions
    assert service._snapshot_payload_sha256(chosen)==digest==service._snapshot_payload_sha256(exact)


def test_commit_outcome_error_is_not_a_confirmed_rollback(tmp_path,monkeypatch):
    from contextlib import contextmanager
    storage,service,source,store=_setup(tmp_path,cost=1.251)
    original=storage.connection_manager.write_transaction
    @contextmanager
    def commit_then_fail():
        with original() as conn:
            yield conn
        raise RuntimeError('synthetic unknown commit outcome')
    monkeypatch.setattr(storage.connection_manager,'write_transaction',commit_then_fail)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    assert storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途').exact_avg_cost==Decimal('1.251')


def test_fixed_historical_v2_is_not_a_new_cost_proof(tmp_path):
    from src.app.futu_sync_evidence import futu_holdings_digest_matches
    storage,service,source,store=_setup(tmp_path)
    rows=storage.get_holdings_fresh(account='lx')
    # Captured from the unchanged v0.2.38 algorithm for this synthetic row.
    receipt=dict(holdings_digest='6eca644dd2b7461031917f48c2ca178ca1e16f6691b83e01e2374ae778474dae',
                 holdings_digest_version='pm.futu_holdings_digest.v2')
    assert futu_holdings_digest_matches(receipt,rows)
    rows[0].avg_cost=Decimal('1.251')
    assert futu_holdings_digest_matches(receipt,rows)
    assert not futu_holdings_digest_matches(receipt,rows,require_cost_proof=True)


def test_digest_distinguishes_none_zero_and_exact_low_digits(tmp_path):
    storage,service,source,store=_setup(tmp_path)
    row=storage.get_holdings_fresh(account='lx')[0]
    digests=[]
    for cost in (None,Decimal('0'),Decimal('1.25'),Decimal('1.2500000000000002')):
        current=Holding(**{**row.model_dump(),'avg_cost':cost})
        digests.append(futu_holdings_digest([current]))
    assert len(set(digests))==4


@pytest.mark.parametrize('backend', ['sqlite','feishu'])
def test_negative_cost_excludes_exception_without_expanding_source_rejection(tmp_path,backend):
    storage,service,source,store=_setup(tmp_path,backend=backend,cost=math.nextafter(0.0,-math.inf))
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert result['cost_basis_exception_count']==0
    if backend=='sqlite':
        assert not result['success'] and result['positions_transaction_rolled_back']
        assert result['write_stage']=='positions'
        assert 'NUMERIC_PRECISION_EXCEEDED' in result['error']
        assert storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途').exact_avg_cost==Decimal('1.25')
    else:
        assert result['success'],result
        assert storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途').exact_avg_cost==source.positions[0].exact_average_cost


def test_activity_missing_remains_exact_and_error_does_not_expose_source_cost(tmp_path):
    storage,service,source,store=_setup(tmp_path,activity={'today_trd_val':'N/A'})
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert not result['success'] and result['positions_transaction_rolled_back']
    assert result['cost_basis_exception_count']==0
    assert '1.2500000000000002' not in result['error']


def test_dry_run_decisions_do_not_persist_or_expose_raw_digits(tmp_path):
    storage,service,source,store=_setup(tmp_path)
    seq=storage.get_write_seq()
    result=service.sync_portfolio(account='lx',dry_run=True)
    assert result['success'] and result['cost_basis_exception_count']==1
    assert storage.get_write_seq()==seq
    assert store.latest('lx') is None
    assert '1.2500000000000002' not in str(result)


def test_feishu_inexact_readback_never_claims_rollback(tmp_path):
    storage,service,source,store=_setup(tmp_path,backend='feishu',cost=1.251)
    original=storage.client.batch_update_records
    def stale(table,records):
        result=original(table,records)
        for row in storage.client.rows.values():
            if row['fields']['asset_id']==source.positions[0].asset_id:
                row['fields']['avg_cost']='1.25'
        return result
    storage.client.batch_update_records=stale
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    assert result['stages']['securities_cash']['status']=='pending'


@pytest.mark.parametrize('kind,market', [('DRVT','HK'),('OPTION','US'),('STOCK','HK'),('STOCK','US')])
def test_cleared_and_no_row_zero_targets(tmp_path,kind,market):
    storage,service,source,store=_setup(tmp_path,kind=kind,market=market)
    old=source.positions[0]
    zero=FutuOpenApiBalanceProvider(acc_id=123)._position_snapshot(
        dict(code=old.raw_code,stock_name='Synthetic',qty=0,average_cost=0,
             currency=old.currency,position_side='LONG'),kind,
        contract_multiplier=old.contract_multiplier)
    from dataclasses import replace
    # Replace only the portfolio container: retain the position's original numeric facts.
    empty_source=replace(source,positions=(zero,))
    service.provider=SimpleNamespace(fetch_portfolio=lambda:empty_source)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert result['success'],result
    actual=storage.get_holding_fresh(old.asset_id,'lx','富途')
    assert actual.exact_quantity==0 and actual.exact_avg_cost is None
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute('DELETE FROM holdings WHERE asset_id=?',(old.asset_id,))
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert result['success'],result


@pytest.mark.parametrize('read_number',[4,5])
def test_reconcile_and_final_read_reject_one_step_drift_without_raw_leak(tmp_path,monkeypatch,read_number):
    storage,service,source,store=_setup(tmp_path)
    original=storage.get_holdings_fresh
    calls=0
    def drift(**kwargs):
        nonlocal calls
        calls+=1
        if calls==read_number:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET avg_cost='1.2500000000000002' WHERE asset_id=?",(source.positions[0].asset_id,))
        return original(**kwargs)
    monkeypatch.setattr(storage,'get_holdings_fresh',drift)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    assert result['reconciliation']['datasets']['pm.cost_basis']['status']=='untrusted'
    assert '1.2500000000000002' not in str(result)
    assert result['write_stage']==('reconciliation' if read_number==4 else 'final_readback')
    assert store.latest('lx')['cost_basis_decisions'][0]['observed_cost']=='1.2500000000000002'


def test_null_is_not_zero_in_final_sqlite_cost_proof(tmp_path):
    storage,service,source,store=_setup(tmp_path,cost=1.251)
    base=storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途')
    seq=storage.get_write_seq()
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute("CREATE TRIGGER null_to_zero AFTER UPDATE OF avg_cost ON holdings BEGIN UPDATE holdings SET avg_cost='0' WHERE record_id=NEW.record_id; END")
    with pytest.raises(Exception) as caught:
        storage.upsert_holdings_bulk([Holding(**{**base.model_dump(),'avg_cost':None})],mode='replace')
    assert caught.value.holdings_batch_rolled_back
    assert storage.get_write_seq()==seq
    assert storage.get_holding_fresh(base.asset_id,'lx','富途').exact_avg_cost==Decimal('1.25')


def test_insert_trigger_cannot_rewrite_updated_row_and_batch_rolls_back(tmp_path):
    storage,service,source,store=_setup(tmp_path,cost=1.251)
    base=storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途')
    seq=storage.get_write_seq()
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute(f"CREATE TRIGGER insert_rewrites_previous AFTER INSERT ON holdings BEGIN UPDATE holdings SET avg_cost='1.249' WHERE asset_id='{base.asset_id}'; END")
    new=Holding(**{**base.model_dump(),'record_id':None,'asset_id':'ZZ_NEW','avg_cost':Decimal('1.251')})
    updated=Holding(**{**base.model_dump(),'avg_cost':Decimal('1.251')})
    with pytest.raises(Exception) as caught:
        storage.upsert_holdings_bulk([updated,new],mode='replace')
    assert caught.value.holdings_batch_rolled_back
    assert storage.get_write_seq()==seq
    assert storage.get_holding_fresh('ZZ_NEW','lx','富途') is None
    assert storage.get_holding_fresh(base.asset_id,'lx','富途').exact_avg_cost==Decimal('1.25')


def test_additive_duplicate_exact_overrides_are_proven(tmp_path):
    from decimal import localcontext
    storage,service,source,store=_setup(tmp_path)
    base=storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途')
    inputs=[Holding(asset_id=base.asset_id,asset_name='Synthetic',asset_type='option',
            account='lx',broker='富途',quantity=Decimal('0.000000000001'),currency='HKD') for _ in range(3)]
    with localcontext() as ctx:
        ctx.prec=6
        storage.upsert_holdings_bulk(inputs,mode='additive')
    actual=storage.get_holding_fresh(base.asset_id,'lx','富途')
    assert actual.exact_quantity==Decimal('2.000000000003')
    assert actual.exact_avg_cost==Decimal('1.25')


def test_cash_transaction_failure_keeps_committed_positions_and_warning(tmp_path):
    storage,service,source,store=_setup(tmp_path,cost=1.251)
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute("CREATE TRIGGER bad_cash AFTER INSERT ON holdings WHEN NEW.asset_id='CNY-CASH' BEGIN UPDATE holdings SET quantity='bad' WHERE record_id=NEW.record_id; END")
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert result['stages']['positions']['status']=='succeeded'
    assert result['stages']['securities_cash']['status']=='failed'
    assert result['stages']['fund_mmf']['status']=='not_run'
    assert not result.get('positions_transaction_rolled_back')
    assert storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途').exact_avg_cost==Decimal('1.251')
    assert store.latest('lx')['partial_write_possible']


def test_cli_http_lynx_and_receipt_do_not_export_private_cost_decisions(tmp_path,monkeypatch,capsys):
    from argparse import Namespace
    from scripts import pm
    from src.service.http import create_app
    from test_service_http import _client
    from src.service.lynx_http import _lossless_futu_sync_payload, _snapshot_sqlite_futu_decimal_rows
    from src.app.futu_sync_receipt_service import FutuSyncReceiptService
    storage,service,source,store=_setup(tmp_path)
    before=_snapshot_sqlite_futu_decimal_rows(storage,'lx')
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    after=_snapshot_sqlite_futu_decimal_rows(storage,'lx')
    assert result['success']
    raw='1.2500000000000002'
    monkeypatch.setattr(pm,'_service_or_fallback',lambda *args,**kwargs:result)
    pm.cmd_futu_sync(Namespace(account='lx',dry_run=False,confirm=True,allow_empty_stock_snapshot=False,json=True))
    assert raw not in capsys.readouterr().out
    response=_client(create_app(service=SimpleNamespace(sync_futu_holdings=lambda **kwargs:result))).post(
        '/api/v1/futu/holdings/sync',json=dict(account='lx',dry_run=False,confirm=True))
    assert response.status_code==200,response.text
    assert raw not in response.text and 'cost_basis_decisions' not in response.text
    lynx=_lossless_futu_sync_payload(result,before_rows=before,after_rows=after)
    assert raw not in str(lynx) and 'cost_basis_decisions' not in lynx
    assert raw not in FutuSyncReceiptService.build_message(result)
    assert store.latest('lx')['cost_basis_decisions'][0]['observed_cost']==raw


def test_changed_baseline_stops_before_write_and_keeps_private_decision(tmp_path,monkeypatch):
    storage,service,source,store=_setup(tmp_path)
    original=storage.get_holdings_fresh
    calls=0
    def change_before_diff(**kwargs):
        nonlocal calls
        calls+=1
        if calls==2:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET avg_cost='1.249'")
        return original(**kwargs)
    monkeypatch.setattr(storage,'get_holdings_fresh',change_before_diff)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert not result['success'] and result['partial_write_possible'] is False
    assert result['failure_reason_code']=='FUTU_POSITION_DIFF_INVALID'
    assert '1.2500000000000002' not in str(result)
    assert store.latest('lx')['cost_basis_decisions'][0]['adopted_cost']=='1.25'
    assert store.latest('lx')['cost_basis_decisions'][0]['observed_cost']=='1.2500000000000002'


def _r2_quality_source(tmp_path,monkeypatch,service,snapshot):
    from dataclasses import replace
    from src import config
    from test_pm_quality import _configure,_receipt
    monkeypatch.setattr(config,'_cached_config',None)
    _configure(monkeypatch,tmp_path)
    metadata=_receipt()['source_metadata']
    snapshot=replace(snapshot,account_id=123456,
        account_fingerprint=metadata['account_fingerprint'],profile_fingerprint=metadata['profile_fingerprint'],
        observed_at_utc='2026-07-26T09:59:00Z',cash_read_started_at='2026-07-26T09:58:59Z')
    service.provider=SimpleNamespace(fetch_portfolio=lambda:snapshot)
    return snapshot


def _r2_assert_rejected_views(tmp_path,storage,store,result,failed_datasets):
    from datetime import UTC,datetime
    import json
    from src.app.quality.service import PMQualityService
    from src.app.quality.artifact import QualityArtifactStore
    from src.app.futu_sync_receipt_service import FutuSyncReceiptService
    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    latest=store.latest('lx')
    history=json.loads((store.root/'lx'/'history'/f"{result['sync_run_id']}.json").read_text())
    for view in (result,latest,history):
        assert not view['success'] and view['reconciliation']['status']=='untrusted'
        assert all(view['reconciliation']['datasets'][key]['status']=='untrusted' for key in failed_datasets)
    quality=PMQualityService(storage,receipt_store=store,
        artifact_store=QualityArtifactStore(tmp_path/'quality.json'),
        now_fn=lambda:datetime(2026,7,26,10,tzinfo=UTC)).refresh(accounts=['lx'])
    datasets={item['dataset_id']:item for item in quality['datasets']}
    assert all(datasets[key]['status']=='untrusted' for key in failed_datasets)
    for key in failed_datasets:
        dataset=datasets[key]
        assert dataset['required_evidence_complete'] is False and dataset['usable_for']==[]
        assert dataset['blocked_by'] and dataset['blocked_consumers']
        assert all(check['status']=='fail' and check['severity']=='blocking' for check in dataset['checks'])
        assert set(dataset['blocked_consumers'])<=set(quality['summary']['blocking_consumers'])
        incident=next(item for item in quality['incidents'] if item['subject_id']==key)
        assert incident['blocked_consumers']==dataset['blocked_consumers']
    assert '可能已部分写入' in FutuSyncReceiptService.build_message(result)
    assert '已证实回滚' not in FutuSyncReceiptService.build_message(result)


@pytest.mark.parametrize('changes,failed',[
    ({'quantity':'3'},['pm.holdings_quantity']),
    ({'contract_multiplier':100},['pm.holdings_quantity']),
    ({'quantity':'3','avg_cost':'1.249'},['pm.holdings_quantity','pm.cost_basis']),
    ({'quantity':'3','avg_cost':'1.249','contract_multiplier':100},['pm.holdings_quantity','pm.cost_basis'])])
def test_r2_final_batch_mismatches_reject_all_corresponding_views(tmp_path,monkeypatch,changes,failed):
    storage,service,source,store=_setup(tmp_path,cost=1.251)
    source=_r2_quality_source(tmp_path,monkeypatch,service,source)
    original=storage.get_holdings_fresh
    calls=0
    def drift(**kwargs):
        nonlocal calls
        calls+=1
        if calls==5:
            with sqlite3.connect(storage.db_path) as conn:
                for field,value in changes.items():
                    conn.execute(f'UPDATE holdings SET {field}=? WHERE asset_id=?',(value,source.positions[0].asset_id))
        return original(**kwargs)
    monkeypatch.setattr(storage,'get_holdings_fresh',drift)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    fields={field for verdict in result['reconciliation']['datasets'].values()
            for difference in verdict.get('differences',()) for field in difference.get('fields',())}
    assert set(changes)<=fields
    _r2_assert_rejected_views(tmp_path,storage,store,result,failed)


@pytest.mark.parametrize('backend',['sqlite','feishu'])
@pytest.mark.parametrize('drift',[None,'0','1.249','delete'])
def test_r2_absent_existing_zero_contract_has_independent_final_target(tmp_path,monkeypatch,backend,drift):
    storage,service,source,store=_setup(tmp_path,cost=1.251,backend=backend)
    source=_r2_quality_source(tmp_path,monkeypatch,service,source)
    zero=Holding(asset_id='HK.GONE128',asset_name='Synthetic zero',asset_type='option',
        account='lx',broker='富途',quantity=0,avg_cost=None,contract_multiplier=500,currency='HKD')
    storage.upsert_holdings_bulk([zero],mode='replace')
    original=storage.get_holdings_fresh
    calls=0
    def changed(**kwargs):
        nonlocal calls
        calls+=1
        if calls==5 and drift is not None:
            if backend=='sqlite':
                with sqlite3.connect(storage.db_path) as conn:
                    if drift=='delete':
                        conn.execute("DELETE FROM holdings WHERE asset_id='HK.GONE128'")
                    else:
                        conn.execute("UPDATE holdings SET avg_cost=? WHERE asset_id='HK.GONE128'",(drift,))
            else:
                for record_id,row in list(storage.client.rows.items()):
                    if row['fields']['asset_id']=='HK.GONE128':
                        if drift=='delete':
                            del storage.client.rows[record_id]
                        else:
                            row['fields']['avg_cost']=drift
        return original(**kwargs)
    monkeypatch.setattr(storage,'get_holdings_fresh',changed)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    if drift is None:
        assert result['success'],result
    else:
        failed=['pm.cost_basis'] if drift!='delete' else ['pm.cost_basis','pm.holdings_quantity']
        _r2_assert_rejected_views(tmp_path,storage,store,result,failed)


def test_r2_collects_multiple_managed_rows_not_just_first_failure(tmp_path,monkeypatch):
    storage,service,source,store=_setup(tmp_path,cost=1.251)
    zero=Holding(asset_id='HK.GONE128',asset_name='Synthetic',asset_type='option',account='lx',broker='富途',
                 quantity=0,avg_cost=None,contract_multiplier=500,currency='HKD')
    storage.upsert_holdings_bulk([zero],mode='replace')
    original=storage.get_holdings_fresh
    calls=0
    def drift(**kwargs):
        nonlocal calls
        calls+=1
        if calls==5:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET quantity='3' WHERE asset_id=?",(source.positions[0].asset_id,))
                conn.execute("UPDATE holdings SET avg_cost='0' WHERE asset_id='HK.GONE128'")
        return original(**kwargs)
    monkeypatch.setattr(storage,'get_holdings_fresh',drift)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert result['reconciliation']['datasets']['pm.holdings_quantity']['status']=='untrusted'
    assert result['reconciliation']['datasets']['pm.cost_basis']['status']=='untrusted'
    assert 'HK.GONE128' in result['reconciliation']['datasets']['pm.cost_basis']['diff_subjects']


@pytest.mark.parametrize('kind,market,quantity,side',[
    ('DRVT','HK',2,'LONG'),('OPTION','US',-2,'SHORT'),('STOCK','US',0,'LONG'),('STOCK','HK',0,'LONG')])
def test_r2_negative_values_keep_v038_source_validation(kind,market,quantity,side):
    cost=-1.25
    provider=FutuOpenApiBalanceProvider(acc_id=123)
    position=provider._position_snapshot(dict(code=f'{market}.SYNTH128',stock_name='Synthetic',
        qty=quantity,average_cost=cost,currency='HKD' if market=='HK' else 'USD',position_side=side),
        kind,contract_multiplier=500 if kind in {'DRVT','OPTION'} else None)
    FutuBalanceSyncService._validate_authoritative_positions(SimpleNamespace(positions=(position,)))


@pytest.mark.parametrize('backend',['sqlite','feishu'])
@pytest.mark.parametrize('kind,market,quantity,side',[
    ('DRVT','HK',0,'LONG'),('OPTION','US',0,'SHORT'),('STOCK','HK',0,'LONG'),('STOCK','US',0,'LONG')])
def test_r2_negative_zero_cost_keeps_original_clear_semantics(tmp_path,backend,kind,market,quantity,side):
    from dataclasses import replace
    storage,service,source,store=_setup(tmp_path,backend=backend,kind=kind,market=market)
    previous=source.positions[0]
    zero=FutuOpenApiBalanceProvider(acc_id=123)._position_snapshot(dict(
        code=previous.raw_code,stock_name='Synthetic',qty=quantity,
        average_cost=math.nextafter(0.0,-math.inf),currency=previous.currency,position_side=side),
        kind,contract_multiplier=previous.contract_multiplier)
    source=replace(source,positions=(zero,))
    service.provider=SimpleNamespace(fetch_portfolio=lambda:source)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert result['success'],result
    assert result['cost_basis_exception_count']==0
    row=storage.get_holding_fresh(zero.asset_id,'lx','富途')
    assert row.exact_quantity==0 and row.exact_avg_cost is None
    # A source zero that truly had no original row is still allowed.
    if backend=='sqlite':
        with sqlite3.connect(storage.db_path) as conn:
            conn.execute('DELETE FROM holdings WHERE asset_id=?',(zero.asset_id,))
    else:
        for rid,record in list(storage.client.rows.items()):
            if record['fields']['asset_id']==zero.asset_id:
                del storage.client.rows[rid]
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert result['success'],result


@pytest.mark.parametrize('kind,quantity,cost,reason',[
    ('STOCK',2,-1.25,'average_cost_negative'),
    ('STOCK',2,None,'average_cost_missing'),
    ('STOCK',0,float('nan'),'average_cost_invalid'),
    ('OPTION',0,float('inf'),'average_cost_invalid'),
    ('DRVT',0,True,'average_cost_invalid'),
    ('OPTION',2,False,'average_cost_invalid')])
def test_r2_original_source_invalid_cost_checks_remain(kind,quantity,cost,reason):
    provider=FutuOpenApiBalanceProvider(acc_id=123)
    position=provider._position_snapshot(dict(code='HK.SYNTH128',stock_name='Synthetic',qty=quantity,
        average_cost=cost,currency='HKD',position_side='LONG'),kind,
        contract_multiplier=500 if kind in {'OPTION','DRVT'} else None)
    with pytest.raises(ValueError,match=reason):
        FutuBalanceSyncService._validate_authoritative_positions(SimpleNamespace(positions=(position,)))


@pytest.mark.parametrize('quantity',[0,1])
def test_r2_unknown_option_market_scope_is_not_expanded(tmp_path,monkeypatch,quantity):
    storage,service,source,store=_setup(tmp_path,cost=1.251)
    outside=Holding(asset_id='US.OUTSIDE128',asset_name='Synthetic',asset_type='option',
        account='lx',broker='富途',quantity=quantity,avg_cost=None,contract_multiplier=100,currency='USD')
    storage.upsert_holdings_bulk([outside],mode='replace')
    original=storage.get_holdings_fresh
    calls=0
    def drift_outside(**kwargs):
        nonlocal calls
        calls+=1
        if calls==5:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET avg_cost='0' WHERE asset_id='US.OUTSIDE128'")
        return original(**kwargs)
    monkeypatch.setattr(storage,'get_holdings_fresh',drift_outside)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    if quantity==0:
        assert result['success'],result
    else:
        assert not result['success'] and not result['partial_write_possible']
        assert 'cannot prove complete option position slice' in result['error']
        assert storage.get_holding_fresh(source.positions[0].asset_id,'lx','富途').exact_avg_cost==Decimal('1.25')


@pytest.mark.parametrize('failure',['timeout','invalid_row'])
def test_r2_unavailable_final_position_read_cannot_reuse_prior_trust(tmp_path,monkeypatch,failure):
    storage,service,source,store=_setup(tmp_path,cost=1.251)
    _r2_quality_source(tmp_path,monkeypatch,service,source)
    original=storage.get_holdings_fresh
    calls=0
    def fail_final(**kwargs):
        nonlocal calls
        calls+=1
        if calls==5:
            if failure=='timeout':
                raise TimeoutError('synthetic final read unavailable')
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET quantity='bad' WHERE asset_id=?",(source.positions[0].asset_id,))
        return original(**kwargs)
    monkeypatch.setattr(storage,'get_holdings_fresh',fail_final)
    result=service.sync_portfolio(account='lx',dry_run=False,confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    for view in (result,store.latest('lx')):
        assert view['reconciliation']['status']=='unavailable'
        assert all(view['reconciliation']['datasets'][key]['status']=='unavailable'
                   for key in ('pm.holdings_quantity','pm.cost_basis'))
