from datetime import UTC, date, datetime
import json
from types import SimpleNamespace

import pytest

from src.maintenance.sqlite_migration import _build_nav_parity_precheck, _extract_sanitized_nav_diagnostic
from tests.test_om_v1_dual_backend_parity import (
    _seed_complete_parity_env, _strict_offline_guard as _strict_offline_guard, _FrozenPriceFetcher,
    _StubFutuSyncService,
)


@pytest.mark.parametrize('market,hour,minute,ready', [('US', 21, 15, False), ('US', 21, 16, True), ('HK', 8, 30, False), ('HK', 8, 31, True), ('SECRET', 8, 31, False)])
def test_three_account_nav_precheck_only_reveals_whitelisted_markets(market, hour, minute, ready):
    from src.app.nav_finality import NavWriteContext
    accounts = ['first', 'second', 'third']
    final = NavWriteContext(status='final', writer='daily-nav-job', write_reason='daily_job', nav_date=date(2026,12,15)).to_details()
    storage = SimpleNamespace(
        get_holdings=lambda account: [SimpleNamespace(quantity=1, asset_type='option', asset_id=market+'.PRIVATE-CONTRACT')],
        get_nav_on_date=lambda account, day: SimpleNamespace(details={'finality': final}) if day.day == 15 else None,
    )
    calendar = SimpleNamespace(explain=lambda day: {'reason': 'business_day', 'business_day': True, 'markets': {'US': True, 'HK': True}})
    result = _build_nav_parity_precheck(storage, accounts, '2026-12-15', '2026-12-16', calendar=calendar, now_utc=datetime(2026,12,16,hour,minute,tzinfo=UTC))
    assert result['scenario_b']['window_ready'] is ready
    assert len(result['scenario_b']['account_context']) == 3
    assert result['scenario_b']['none_finalized']
    assert 'PRIVATE-CONTRACT' not in json.dumps(result)
    if market == 'SECRET':
        assert 'SECRET' not in json.dumps(result)


def test_nav_diagnostic_drops_all_untrusted_text():
    result = _extract_sanitized_nav_diagnostic({'account':'test','status':'SECRET','stage':'SECRET', 'error':'CREDENTIAL', 'warnings':['PRIVATE-STOCK'], 'failure':{'first_error_category':'SECRET','exception_type':'SECRET','first_error_market':'PRIVATE','missing_price_count':True}})
    assert 'SECRET' not in json.dumps(result)
    assert 'CREDENTIAL' not in json.dumps(result)
    assert 'PRIVATE' not in json.dumps(result)
    assert result['missing_price_count'] is None


@pytest.mark.usefixtures('_strict_offline_guard')
def test_l2_precheck_and_diagnostics_remain_separate_from_strict_parity(tmp_path, monkeypatch):
    from src.app.business_calendar_service import BusinessCalendarService
    from src.maintenance.sqlite_migration import verify_l2_parity
    data, effects, operation, staging, storage = _seed_complete_parity_env(tmp_path, monkeypatch)
    from src.maintenance import sqlite_migration
    original_storage = sqlite_migration.SqliteStorage
    prefetch_data_dirs = []
    def isolated_storage(**kwargs):
        if kwargs.get('db_path') == staging.resolve():
            prefetch_data_dirs.append(kwargs.get('data_dir'))
        return original_storage(**kwargs)
    monkeypatch.setattr(sqlite_migration, 'SqliteStorage', isolated_storage)
    result = verify_l2_parity(feishu_storage=storage, sqlite_path=staging, accounts=['lx','hb'],
        as_of_month='2026-01', price_fetcher=_FrozenPriceFetcher(), calendar=BusinessCalendarService(holidays=()),
        data_dir=data, effects_db_path=effects, operation_db_path=operation,
        existing_nav_date='2026-01-15', calculable_nav_date='2026-01-16', now_utc=datetime(2026,1,17,12,tzinfo=UTC),
        futu_sync_service_factory=lambda s,a: _StubFutuSyncService())
    assert result['nav_precheck']['scenario_a']['all_finalized']
    assert result['nav_precheck']['scenario_b']['window_ready']
    assert set(result['nav_diagnostics']) == {'feishu','sqlite'}
    assert result['ok'], result
    assert prefetch_data_dirs == [data.resolve()]


@pytest.mark.parametrize('asset_id', ['US', 'HK', 'US.', 'HK.', 'US. '])
def test_nav_precheck_rejects_missing_option_contract(asset_id):
    storage = SimpleNamespace(get_holdings=lambda account: [SimpleNamespace(quantity=1, asset_type='option', asset_id=asset_id)], get_nav_on_date=lambda account, day: None)
    calendar = SimpleNamespace(explain=lambda day: {'reason':'business_day', 'business_day':True, 'markets':{'US':True,'HK':True}})
    result = _build_nav_parity_precheck(storage, ['test'], '2026-12-15', '2026-12-16', calendar=calendar, now_utc=datetime(2026,12,17,tzinfo=UTC))
    assert result['scenario_b']['account_context']['test']['option_markets'] == ['INVALID']
    assert result['scenario_b']['window_ready'] is False


@pytest.mark.parametrize('status', ['valid', 'valid_with_warnings', 'holdings_confirmation_required', 'holdings_preflight_failed', 'holdings_evidence_unavailable'])
def test_diagnostic_preserves_preflight_vocabulary(status):
    assert _extract_sanitized_nav_diagnostic({'holdings_preflight': {'status': status}})['preflight_status'] == status


@pytest.mark.parametrize('blocked', [False, True])
def test_real_preflight_status_survives_recorder_diagnostic(tmp_path, monkeypatch, blocked):
    from src.app.account_nav_recorder_service import AccountNavRecorderService
    from src.app.operation_state_store import OperationStateStore
    from tests.test_holdings_nav_preflight_service import RawStorage, _raw, _service
    storage = RawStorage([_raw('cash')])
    gate = _service(storage, store=OperationStateStore(db_path=tmp_path/'op.sqlite3', data_dir=tmp_path))
    if blocked:
        def refuse(*args, **kwargs):
            raise RuntimeError('PRIVATE-STOCK BROKER 999 CREDENTIAL')
        monkeypatch.setattr(gate.workflow, 'materialize_preflight_plan', refuse)
    read = SimpleNamespace(build_snapshot=lambda **kw: (_ for _ in ()).throw(PermissionError('PRIVATE-STOCK BROKER 999 CREDENTIAL')))
    result = AccountNavRecorderService(account='lx', storage=storage, portfolio=None, read_service=read, holdings_preflight=gate).record(nav_date='2026-12-16', dry_run=not blocked, confirm=blocked)
    diagnostic = _extract_sanitized_nav_diagnostic(result)
    assert diagnostic['preflight_status'] == ('holdings_preflight_failed' if blocked else 'valid')
    assert diagnostic['stage'] == ('holdings_preflight' if blocked else 'valuation_snapshot')
    assert diagnostic['exception_type'] == (None if blocked else 'PermissionError')
    if blocked:
        assert diagnostic['first_error_category'] == diagnostic['final_error_category'] == 'holdings_preflight_failed'
    for secret in ('PRIVATE-STOCK', 'BROKER', '999', 'CREDENTIAL'):
        assert secret not in json.dumps(diagnostic)


def test_cash_flow_refusal_keeps_structured_reason_and_diagnostic():
    from src.app.account_nav_recorder_service import AccountNavRecorderService
    from src.domain.cash_flow_contracts import CashFlowDatasetRefusal
    def refuse(**kwargs):
        raise CashFlowDatasetRefusal(reason_code='CASH_FLOW_DATASET_BLOCKED', message='PRIVATE-STOCK BROKER 999 CREDENTIAL')
    result = AccountNavRecorderService(account='test', storage=None, portfolio=SimpleNamespace(build_cash_flow_dataset=refuse), read_service=None).record(nav_date='2026-12-16', snapshot={'valuation':SimpleNamespace(warnings=[]), 'normalized_valuation':SimpleNamespace(rows=[])})
    assert result['failure']['code'] == 'CASH_FLOW_DATASET_BLOCKED'
    assert result['failure']['blockers'] == []
    diagnostic = _extract_sanitized_nav_diagnostic(result)
    assert diagnostic['stage'] == 'cash_flow_dataset'
    assert diagnostic['exception_type'] == 'CashFlowDatasetRefusal'
    assert diagnostic['first_error_category'] == diagnostic['final_error_category'] == 'cash_flow_dataset_blocked'
    assert diagnostic['status'] == 'failed'
    assert 'PRIVATE' not in json.dumps(diagnostic)


@pytest.fixture(autouse=True)
def _custom_deployment_nav_scope(nav_scope_config):
    nav_scope_config(['lx', 'hb', 'sy'])
