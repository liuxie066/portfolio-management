"""LX/SY business scope is independent of full historical storage."""
import copy
import json
import sqlite3
from decimal import Decimal

import pytest

from src.app.daily_nav_job_service import DailyNavJobService
from src.app.cash_flow_effect_service import CashFlowEffectService
from src.maintenance import sqlite_migration as migration
from src.storage.sqlite.backup import backup_consistent_recovery, restore_consistent_recovery
from tests.test_parity_option_close_cache import (
    seed_options, CountingCloses, evidence, NOW,
    _strict_offline_guard,  # noqa: F401
)
from tests.test_om_v1_dual_backend_parity import _FrozenPriceFetcher
from tests.test_portfolio_scheduled_job import _run


def test_scheduled_normal_and_resume_are_two_accounts(tmp_path):
    for mode in ('morning', 'morning-resume'):
        directory = tmp_path / mode
        directory.mkdir()
        result, calls, _ = _run(directory, mode)
        assert result.returncode == 0
        assert calls[-1] == 'daily-job --accounts lx,sy --write --confirm --json --no-service|port=unset'


def test_daily_explicit_hb_is_rejected_before_calendar_or_storage():
    service = DailyNavJobService.__new__(DailyNavJobService)
    # No dependencies are initialized: invalid scope must be rejected first.
    with pytest.raises(ValueError, match='nav.accounts'):
        service.run(accounts=['lx', 'hb'], include_disabled_accounts=True, sync_futu_cash_mmf=True)


def test_two_account_full_parity_rounds_restore_keep_hb(tmp_path, monkeypatch):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    # HB is historical only; it has no Scenario A NAV at the required date.
    for row in storage.client.tables['nav_history']:
        if row['fields'].get('account') == 'hb' and row['fields']['date'] == '2026-01-15':
            row['fields']['date'] = '2026-01-14'
            row['fields']['details'] = json.dumps({'finality': {'status': 'final', 'nav_date': '2026-01-14'}})
    from src.feishu_storage import FeishuStorage
    storage = FeishuStorage(client=storage.client)
    path = tmp_path / 'scoped.sqlite3'
    migration.import_feishu_to_sqlite(target_path=path, feishu_storage=storage, dry_run=False, confirm=True,
        data_dir=data, effects_db_path=data / 'cash_flow_effects.sqlite3')
    before = copy.deepcopy(storage.client.tables)
    seen = []
    original = CashFlowEffectService.scan

    def scan(self, *, account=None, **kwargs):
        seen.append(account)
        return original(self, account=account, **kwargs)

    monkeypatch.setattr(CashFlowEffectService, 'scan', scan)
    counter = CountingCloses(limit=10000)
    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', counter)
    first = None
    for round_number in (1, 2, 3):
        if round_number == 3:
            bundle = tmp_path / 'bundle'
            backup_consistent_recovery(out_dir=bundle, data_dir=data, db_path=path,
                effects_db_path=data / 'cash_flow_effects.sqlite3', operation_db_path=data / 'pm_operation_state.sqlite3')
            data = tmp_path / 'empty-restored'
            assert not data.exists()
            restore_consistent_recovery(from_dir=bundle, target_data_dir=data, verify_only=False, confirm=True)
            path = data / 'portfolio.sqlite3'
        result = migration.run_parity_check(sqlite_path=path, feishu_storage=storage,
            as_of_month='2026-01', price_fetcher=_FrozenPriceFetcher(), calendar=calendar, now_utc=NOW,
            data_dir=data, effects_db_path=data / 'cash_flow_effects.sqlite3', operation_db_path=data / 'pm_operation_state.sqlite3',
            existing_nav_date='2026-01-15', calculable_nav_date='2026-01-16')
        assert result['ok'], json.dumps(result, default=str)
        assert result['l2']['accounts'] == ['lx', 'sy']
        assert result['l2']['verified_case_count'] == 25
        assert set(seen) == {'lx', 'sy'}
        plans = result['l2']['nav_scenarios']
        assert plans['feishu'] == plans['sqlite']
        current = plans['sqlite']['scenario_b_calculable_day']
        assert [r['status'] for r in current['items']] == ['dry_run'] * 2
        for row in current['items']:
            assert all(Decimal(str(row[k])).is_finite() for k in ('total_value', 'nav', 'shares', 'share_change', 'mtd_nav_change', 'ytd_nav_change', 'pnl', 'mtd_pnl', 'ytd_pnl'))
            assert isinstance(row['snapshot_plan_digest'], str) and row['snapshot_plan_digest'].strip()
        first = first or current
        assert current == first
        assert sum(counter.requests.values()) == 26 * round_number
        assert storage.client.tables == before
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT count(*) FROM nav_history WHERE account='hb'").fetchone()[0] > 0
        assert result['coverage']['complete_cutover_parity'] is False


@pytest.mark.parametrize('selection', [['hb'], ['lx', 'hb'], [], 'lx,hb'])
def test_invalid_scope_rejected_before_parity_storage_access(selection):
    with pytest.raises(ValueError, match='nav.accounts'):
        migration.run_parity_check(sqlite_path='must-not-open', accounts=selection)
    with pytest.raises(ValueError, match='nav.accounts'):
        migration.run_shadow_workflow_parity(feishu_storage=None, sqlite_path='must-not-open', accounts=selection)
    with pytest.raises(ValueError, match='nav.accounts'):
        migration.verify_l2_parity(feishu_storage=None, sqlite_path='must-not-open', accounts=selection, as_of_month='2026-01')


def test_configured_custom_scope_and_empty_configuration(monkeypatch):
    from src import config
    from src.app.nav_account_scope import nav_accounts, resolve_nav_accounts
    original = config.get
    monkeypatch.setattr(config, 'get', lambda key, default=None: ['alice', 'bob'] if key == 'nav.accounts' else original(key, default))
    assert nav_accounts() == ['alice', 'bob']
    assert resolve_nav_accounts('alice') == ['alice']
    with pytest.raises(ValueError, match='nav.accounts'):
        resolve_nav_accounts('lx')
    monkeypatch.setattr(config, 'get', lambda key, default=None: [] if key == 'nav.accounts' else original(key, default))
    with pytest.raises(ValueError, match='non-empty'):
        resolve_nav_accounts()


def test_service_and_http_reject_hb_without_receipt_or_job(monkeypatch):
    from fastapi.testclient import TestClient
    from src.service.application import PortfolioService
    from src.service.http import create_app
    service = PortfolioService.__new__(PortfolioService)
    service.run_daily_nav_job = lambda **kw: pytest.fail('must not start rejected job')
    result = service.daily_nav_job(accounts=['lx', 'hb'], dry_run=False, confirm=True, include_disabled_accounts=True)
    assert result['error_code'] == 'NAV_ACCOUNT_SCOPE_REJECTED'
    client = TestClient(create_app(service=service), client=('127.0.0.1', 50000))
    response = client.post('/daily-nav-job', json={'accounts': ['hb'], 'dry_run': False, 'confirm': True})
    assert response.json()['error_code'] == 'NAV_ACCOUNT_SCOPE_REJECTED'


def test_default_and_explicit_daily_selection_keep_hb_history(tmp_path, monkeypatch):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    service = DailyNavJobService(storage=storage, portfolio=None, calendar=calendar, default_account='hb')
    assert service._resolve_accounts()['accounts'] == ['lx', 'sy']
    assert service._resolve_accounts(accounts='sy')['accounts'] == ['sy']
    with pytest.raises(ValueError, match='nav.accounts'):
        service._resolve_accounts(accounts='hb', include_disabled_accounts=True)
    assert storage.get_nav_history('hb')
    scoped = migration._ScopedParityStorage(storage, ['lx', 'sy'])
    assert set(scoped.list_account_sources().sources['nav_history']) == {'lx', 'sy'}
    assert {h.account for h in scoped.get_holdings()} == {'lx', 'sy'}


@pytest.mark.parametrize('account', ['lx', 'sy'])
def test_either_futu_sync_failure_blocks_whole_scheduled_group(tmp_path, account):
    result, calls, _ = _run(tmp_path, 'morning', env_update={'FAIL_ACCOUNT': account})
    assert result.returncode == 1
    assert len(calls) == 2
    assert 'daily-job' not in ''.join(calls)


def test_scoped_effect_chains_keep_whole_selected_history(tmp_path, monkeypatch):
    from src.app.cash_flow_effect_store import CashFlowEffectStore, compute_effect_source_hash
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    effects = data / 'cash_flow_effects.sqlite3'
    store = CashFlowEffectStore(effects, data_dir=data)
    source = dict(record_id='historical_move', account='hb', broker='IBKR', currency='CNY',
                  signed_amount='100', flow_date='2026-01-10')
    store.create_version(source=source, source_hash=compute_effect_source_hash(source), state='applied', mode='apply')
    source = dict(source, account='lx')
    store.create_version(source=source, source_hash=compute_effect_source_hash(source), state='applied', mode='apply')
    selected = migration._read_effects_snapshot(effects, ['lx', 'sy'])
    assert [row['version'] for row in selected['cash_flow', 'historical_move']] == [1, 2]
    assert ('cash_flow', 'cf_hb_01') not in selected
    # Irrelevant HB history is not validated by business shadow; global checks still validate it.
    with sqlite3.connect(effects) as conn:
        conn.execute("UPDATE cash_flow_effects SET source_hash='corrupt-hb-history' WHERE record_id='cf_hb_01'")
    assert migration._read_effects_snapshot(effects, ['lx', 'sy']) == selected
    with pytest.raises(Exception, match='hash|digest|corrupt|mismatch'):
        migration._read_effects_snapshot(effects)


def test_foreign_fx_checks_read_only_configured_accounts(tmp_path, monkeypatch):
    from src.app.operation_state_store import OperationStateStore
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    read_accounts = []
    original = storage.get_raw_cash_flows

    def raw(*, account=None, **kwargs):
        read_accounts.append(account)
        assert account in ('lx', 'sy')
        return original(account=account, **kwargs)

    monkeypatch.setattr(storage, 'get_raw_cash_flows', raw)
    result = migration._evaluate_foreign_fx_confirmations_detailed(storage,
        OperationStateStore(data / 'pm_operation_state.sqlite3'), ['lx', 'sy'])
    assert read_accounts == ['lx', 'sy']
    assert result['source_foreign_count'] == result['valid_count'] == 1
    assert set(result['evaluations']) == {'cf_lx_02'}


def test_partial_business_shadow_cannot_authorize_full_storage_cutover(tmp_path, monkeypatch):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    shadow_path = tmp_path / 'scoped-shadow.sqlite3'
    result = migration.run_shadow_workflow_parity(feishu_storage=storage, sqlite_path=path,
        data_dir=data, effects_db_path=data / 'cash_flow_effects.sqlite3', operation_db_path=data / 'pm_operation_state.sqlite3',
        calendar=calendar, out_sqlite_shadow_effects_path=shadow_path)
    assert result['ok']
    assert result['accounts'] == ['lx', 'sy']
    with pytest.raises(migration.MigrationError, match='SCOPED_SHADOW_NOT_CUTOVER_READY'):
        migration._verify_shadow_binding(shadow_path,
            shadow_chains=migration._read_effects_snapshot(shadow_path), live_effects_database_id='unused')


def test_cli_parity_defaults_and_explicit_hb_rejection(tmp_path, monkeypatch, capsys):
    from scripts import pm, migrate_feishu_to_sqlite as standalone
    # Invalid account selection must fail before attempting to resolve credentials / databases.
    for entry in (pm.main, standalone.main):
        arguments = ['parity-check', '--sqlite', str(tmp_path / 'absent.sqlite3'), '--accounts', 'lx,hb', '--json']
        if entry is pm.main:
            arguments.insert(0, 'storage')
        assert entry(arguments) != 0
        assert 'nav.accounts' in capsys.readouterr().out
    assert standalone._parse_csv_accounts(None) is None
    assert standalone._parse_csv_accounts(' ') == []


def test_single_account_diagnostic_is_not_complete_business_parity(tmp_path, monkeypatch):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', CountingCloses(limit=60))
    result = migration.run_parity_check(sqlite_path=path, feishu_storage=storage, accounts=['lx'],
        as_of_month='2026-01', price_fetcher=_FrozenPriceFetcher(), calendar=calendar, now_utc=NOW,
        data_dir=data, effects_db_path=data / 'cash_flow_effects.sqlite3', operation_db_path=data / 'pm_operation_state.sqlite3',
        existing_nav_date='2026-01-15', calculable_nav_date='2026-01-16')
    assert result['ok']
    assert result['mode'] == 'partial_diagnostic'
    assert result['coverage']['complete_business_parity'] is False
    assert result['coverage']['complete_cutover_parity'] is False
    assert result['l2']['complete_business_scope'] is False
    assert result['l2']['accounts'] == ['lx']


def test_selected_account_real_difference_still_fails_strict_http_and_nav(tmp_path, monkeypatch):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    for row in storage.client.tables['holdings']:
        if row['record_id'] == 'h_lx_aapl':
            row['fields']['quantity'] = '9'
    from src.feishu_storage import FeishuStorage
    storage = FeishuStorage(client=storage.client)
    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', CountingCloses(limit=60))
    result = migration.verify_l2_parity(sqlite_path=path, feishu_storage=storage, accounts=['lx', 'sy'],
        as_of_month='2026-01', price_fetcher=_FrozenPriceFetcher(), calendar=calendar, now_utc=NOW,
        data_dir=data, effects_db_path=data / 'cash_flow_effects.sqlite3', operation_db_path=data / 'pm_operation_state.sqlite3',
        existing_nav_date='2026-01-15', calculable_nav_date='2026-01-16')
    assert not result['ok']
    assert result['route_diffs']
    assert result['nav_diffs']


def test_both_cli_default_entries_run_real_scoped_parity(tmp_path, monkeypatch, capsys):
    from scripts import pm, migrate_feishu_to_sqlite as standalone
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    original = migration.run_parity_check
    counter = CountingCloses(limit=10000)
    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', counter)

    def offline(**kwargs):
        assert kwargs['accounts'] is None
        return original(**kwargs, feishu_storage=storage, price_fetcher=_FrozenPriceFetcher(), calendar=calendar, now_utc=NOW)

    monkeypatch.setattr(migration, 'run_parity_check', offline)
    monkeypatch.setattr(standalone, 'run_parity_check', offline)
    for entry in (pm.main, standalone.main):
        arguments = ['parity-check', '--sqlite', str(path), '--data-dir', str(data),
                     '--effects-db', str(data / 'cash_flow_effects.sqlite3'),
                     '--operation-db', str(data / 'pm_operation_state.sqlite3'),
                     '--existing-nav-date', '2026-01-15', '--nav-date', '2026-01-16', '--as-of-month', '2026-01', '--json']
        if entry is pm.main:
            arguments.insert(0, 'storage')
        assert entry(arguments) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['accounts'] == result['shadow']['accounts'] == result['l2']['accounts'] == ['lx', 'sy']
        assert result['l2']['verified_case_count'] == 25


def test_static_l1_retains_hb_and_does_not_require_business_config(tmp_path, monkeypatch, nav_scope_config):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    nav_scope_config([])
    result = migration.run_parity_check(sqlite_path=path, feishu_storage=storage, accounts=['hb'],
        include_shadow=False, include_l2=False)
    assert result['ok']
    assert result['l1']['row_diff_count'] == 0
    assert result['accounts'] == []
    assert result['coverage']['complete_business_parity'] is False
    assert result['coverage']['complete_cutover_parity'] is False


def test_daily_cli_rejects_hb_as_json_before_service_access(monkeypatch, capsys):
    from scripts import pm
    monkeypatch.setattr(pm, '_service_or_fallback', lambda *a, **kw: pytest.fail('must refuse scope before service'))
    assert pm.main(['daily-job', '--accounts', 'lx,hb', '--write', '--confirm', '--json']) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['error_code'] == 'NAV_ACCOUNT_SCOPE_REJECTED'
    assert 'nav.accounts' in result['error']


def _export_shadow(tmp_path, data, path, storage, calendar, name):
    output = tmp_path / (name + '.sqlite3')
    result = migration.run_shadow_workflow_parity(feishu_storage=storage, sqlite_path=path,
        data_dir=data, effects_db_path=data / 'cash_flow_effects.sqlite3', operation_db_path=data / 'pm_operation_state.sqlite3',
        calendar=calendar, out_sqlite_shadow_effects_path=output)
    return result, output


def _reimport_shadow_source(tmp_path, data, storage):
    from src.feishu_storage import FeishuStorage
    fresh = FeishuStorage(client=storage.client)
    path = tmp_path / 'changed-source.sqlite3'
    migration.import_feishu_to_sqlite(target_path=path, feishu_storage=fresh, dry_run=False, confirm=True,
        data_dir=data, effects_db_path=data / 'cash_flow_effects.sqlite3')
    return path, fresh


def test_shadow_scan_proof_excludes_unrelated_hb_changes(tmp_path, monkeypatch):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    def proof(output):
        with sqlite3.connect(output) as conn:
            return {scope: (count, digest) for scope, count, digest in conn.execute(
                "SELECT scope,source_record_count,source_digest FROM cash_flow_scan_runs WHERE scope IN ('lx','sy') ORDER BY started_at")}
    first, output = _export_shadow(tmp_path, data, path, storage, calendar, 'before-hb-change')
    before = proof(output)
    assert {k: v[0] for k, v in before.items()} == {'lx': 2, 'sy': 1}
    for row in storage.client.tables['cash_flow']:
        if row['fields']['account'] == 'hb':
            row['fields']['remark'] = 'unrelated HB historical edit'
    path, storage = _reimport_shadow_source(tmp_path, data, storage)
    second, output = _export_shadow(tmp_path, data, path, storage, calendar, 'after-hb-change')
    assert first['ok'] and second['ok']
    assert proof(output) == before


@pytest.mark.parametrize('old,new', [('lx','hb'), ('sy','hb'), ('hb','lx'), ('hb','sy'), ('lx','sy'), ('sy','lx'), ('lx',None), ('sy',None)])
def test_shadow_identity_moves_and_real_deletions(tmp_path, monkeypatch, old, new):
    from tests.test_om_v1_dual_backend_parity import _dedup
    from src.storage.sqlite.storage import SqliteStorage
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    rows = storage.client.tables['cash_flow']
    changed = next(r for r in rows if r['fields']['account'] == old and r['fields']['currency'] == 'CNY')
    rid = changed['record_id']
    if new is None:
        rows.remove(changed)
    else:
        f = changed['fields']
        f['account'] = new
        f['flow_date'] = '2026-01-11'  # keep the cloned HB/SY fixture's business keys distinct
        f['dedup_key'] = _dedup(f['flow_date'], new, f['broker'], f['amount'], f['currency'])
    # Cross-boundary handling must never use HB finality as an input.
    storage.client.tables['nav_history'] = [r for r in storage.client.tables['nav_history'] if r['fields']['account'] != 'hb']
    path, storage = _reimport_shadow_source(tmp_path, data, storage)
    original_feishu_nav = storage.get_nav_on_date
    def feishu_nav(account, day):
        assert account != 'hb', 'HB NAV must not be read by two-account shadow'
        return original_feishu_nav(account, day)
    monkeypatch.setattr(storage, 'get_nav_on_date', feishu_nav)
    original_sqlite_nav = SqliteStorage.get_nav_on_date
    def sqlite_nav(self, account, day):
        assert account != 'hb', 'HB NAV must not be read by two-account shadow'
        return original_sqlite_nav(self, account, day)
    monkeypatch.setattr(SqliteStorage, 'get_nav_on_date', sqlite_nav)
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    original_create = CashFlowEffectStore.create_version
    def create(self, *args, **kwargs):
        assert kwargs.get('source', {}).get('account') != 'hb', 'must never create HB state in a business shadow'
        return original_create(self, *args, **kwargs)
    monkeypatch.setattr(CashFlowEffectStore, 'create_version', create)
    if new is not None and 'hb' in (old,new):
        with pytest.raises(migration.MigrationError, match='SHADOW_ACCOUNT_BOUNDARY_CHANGE') as caught:
            _export_shadow(tmp_path, data, path, storage, calendar, 'boundary')
        assert caught.value.details['record_id'] == rid
        assert caught.value.details['affected_accounts'] == sorted(set((old,new)) & {'lx','sy'})
        assert not (tmp_path / 'boundary.sqlite3').exists()
    else:
        result, output = _export_shadow(tmp_path, data, path, storage, calendar, 'selected-change')
        assert result['ok']
        chain = migration._read_effects_snapshot(output)['cash_flow', rid]
        assert len(chain) == 2
        assert chain[-1]['deleted'] is (new is None)
        with sqlite3.connect(output) as conn:
            account, source_json = conn.execute('SELECT account,source_json FROM cash_flow_effects WHERE record_id=? ORDER BY version DESC LIMIT 1', (rid,)).fetchone()
        assert account == (old if new is None else new)
        assert json.loads(source_json)['record_id'] == rid
        assert result['new_or_changed_vs_baseline_count'] == 1


@pytest.mark.parametrize('backend', ['feishu_iso', 'sqlite_iso'])
def test_global_fx_history_count_cannot_change_outside_business_scope(tmp_path, monkeypatch, backend):
    from src.app.operation_state_store import OperationStateStore
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    original = migration._clone_isolated_seed_dir
    def inject(seed, dest):
        effects, operation = original(seed, dest)
        if dest.name == backend:
            OperationStateStore(operation, data_dir=dest).record_fx_confirmation(
                confirmation_id='unrelated-hb-extra', record_id='cf_hb_01', source_hash='offline-injection',
                exchange_rate='1', exchange_rate_date='2026-01-10', exchange_rate_source='offline',
                exchange_rate_evidence_type='provider', cny_amount='20000', confirmation={})
        return effects, operation
    monkeypatch.setattr(migration, '_clone_isolated_seed_dir', inject)
    result, output = _export_shadow(tmp_path, data, path, storage, calendar, 'fx-injected')
    assert not result['ok']
    assert result['historical_fx_confirmation_count'] == 1
    assert any('global' in row['reason'] for row in result['fx_diffs'])
    assert result['global_historical_fx_confirmation_counts'] == {'seed': 1, 'feishu': 2 if backend == 'feishu_iso' else 1, 'sqlite': 2 if backend == 'sqlite_iso' else 1}
    assert not output.exists()


NAV_METRICS = ('total_value','nav','shares','share_change','mtd_nav_change','ytd_nav_change','pnl','mtd_pnl','ytd_pnl')


@pytest.mark.parametrize('field', NAV_METRICS)
@pytest.mark.parametrize('value', ['', ' ', 'bad', 'NaN', 'Infinity', '-Infinity'])
def test_each_invalid_nav_metric_is_missing_not_raw_text(field, value):
    metrics = migration._extract_nav_metrics_for_parity({'nav_record': {field: value}})
    assert metrics[field] is None


@pytest.mark.parametrize('field,value,valid', [('pnl','',False), ('nav','NaN',False), ('shares',float('inf'),False), ('total_value','bad',False), ('snapshot_plan_digest','  ',False), ('snapshot_plan_digest',123,False), ('snapshot_plan_digest','',False), ('snapshot_plan_digest',0,False), ('pnl',0,True)])
def test_equal_invalid_two_backend_metrics_do_not_pass_gate(tmp_path, monkeypatch, field, value, valid):
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    monkeypatch.setattr(evidence, '_fetch_opend_daily_closes', CountingCloses(limit=60))
    original = DailyNavJobService.run
    def inject(self, **kwargs):
        result = original(self, **kwargs)
        if str(kwargs.get('nav_date')) == '2026-01-16':
            row = result['items'][0]
            if field == 'snapshot_plan_digest':
                row['nav_result']['snapshot_plan_digest'] = value
            else:
                actual = migration._extract_nav_metrics_for_parity(row)
                record = {metric: actual[metric] for metric in NAV_METRICS}
                assert all(value is not None for value in record.values())
                row['nav_record'] = record
                record[field] = value
                if valid:  # A legitimate finite zero must agree across same-trial duplicate sources.
                    row['nav_result'][field] = value
                    row['report'][field] = value
                    latest = row.get('nav_snapshot', {}).get('latest', {})
                    if latest.get('date') == row['date'] and field in latest:
                        latest[field] = value
        return result
    monkeypatch.setattr(DailyNavJobService, 'run', inject)
    result = migration.run_parity_check(sqlite_path=path, feishu_storage=storage,
        as_of_month='2026-01', price_fetcher=_FrozenPriceFetcher(), calendar=calendar, now_utc=NOW,
        data_dir=data, effects_db_path=data / 'cash_flow_effects.sqlite3', operation_db_path=data / 'pm_operation_state.sqlite3',
        existing_nav_date='2026-01-15', calculable_nav_date='2026-01-16')
    assert result['ok'] is valid
    assert bool(result['l2']['nav_diffs']) is not valid


def test_all_nine_zero_metrics_remain_valid():
    result = migration._extract_nav_metrics_for_parity({'nav_record': dict.fromkeys(NAV_METRICS, 0),
        'nav_result': {'snapshot_plan_digest': 'zero-metrics-valid'}})
    assert all(result[field] == '0' for field in NAV_METRICS)
    assert result['snapshot_plan_digest'] == 'zero-metrics-valid'


def test_ordinary_account_scanner_keeps_complete_source_proof(tmp_path, monkeypatch):
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    data, path, storage, calendar = seed_options(tmp_path, monkeypatch)
    result = CashFlowEffectService(storage=storage,
        store=CashFlowEffectStore(data / 'cash_flow_effects.sqlite3', data_dir=data), calendar=calendar,
        futu_provider_factory=migration._forbid_futu_provider).scan(account='lx', enqueue_receipts=False)
    assert result['scan_run']['source_record_count'] == 4
