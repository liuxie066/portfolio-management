import json
from types import SimpleNamespace
import pytest
from src.app.futu_balance_sync_service import FutuBalanceSyncService
from src.app.futu_sync_reconciler import FutuSyncReconciler
from src.feishu_storage import FeishuStorage
from src.storage.sqlite.storage import SqliteStorage
from src.feishu.repositories.snapshots_repository import SnapshotsRepository
from src.snapshot_models import HoldingSnapshot
from decimal import Decimal
from src.models import Holding
from src.domain.holding_mutations import holding_state_digest
from src.domain.holdings import ProviderNumericFact
from src.app.futu_balance_sync_service import FutuPositionSnapshot


def test_low_cost_digits_are_part_of_concurrency_digest():
    def holding(cost):
        return Holding(asset_id='US.TEST', asset_name='Test', asset_type='us_stock', broker='Futu', account='test', quantity=1, currency='USD', avg_cost=Decimal(cost))
    assert holding_state_digest(holding('10.1234')) != holding_state_digest(holding('10.1244'))


def test_provider_retains_decimal_before_float_compatibility():
    cost = Decimal('123456789.12345671')
    assert ProviderNumericFact.parse(cost).decimal_value == cost
    position = FutuPositionSnapshot('US.TEST', 'Test', 'STOCK', Decimal('1'), cost, 'USD', 'US')
    assert position.exact_average_cost == cost


class MemoryFeishu:
    """Offline wire echo only; this does not prove Feishu server precision."""
    def __init__(self):
        self.rows = {}
        self.writes = 0

    def list_records(self, table, filter_str=None, parse_float=None, **kwargs):
        return list(self.rows.values())

    def get_record_strict(self, table, record_id, parse_float=None, **kwargs):
        return self.rows[record_id]

    def create_record(self, table, fields):
        self.writes += 1
        record_id = f'rec_{len(self.rows)}'
        self.rows[record_id] = {'record_id': record_id, 'fields': dict(fields)}
        return self.rows[record_id]

    def update_record(self, table, record_id, fields):
        self.writes += 1
        self.rows[record_id]['fields'].update(fields)
        return self.rows[record_id]

    def batch_create_records(self, table, records):
        return [self.create_record(table, record['fields']) for record in records]

    def batch_update_records(self, table, records):
        return [self.update_record(table, record['record_id'], record['fields']) for record in records]


@pytest.fixture(params=['feishu', 'sqlite'])
def precision_storage(request, tmp_path, monkeypatch):
    monkeypatch.setenv('PM_DATA_DIR', str(tmp_path))
    if request.param == 'sqlite':
        return SqliteStorage(tmp_path / 'portfolio.sqlite3', auto_initialize=True)
    return FeishuStorage(client=MemoryFeishu())


@pytest.mark.parametrize('market,asset_id,asset_type,currency', [
    ('US', 'TEST', 'us_stock', 'USD'), ('HK', '00700', 'hk_stock', 'HKD')])
def test_futu_cost_precision_matrix(precision_storage, market, asset_id, asset_type, currency):
    storage = precision_storage
    def position(quantity, cost):
        return FutuPositionSnapshot(asset_id, 'Test', 'STOCK', Decimal(str(quantity)), cost, currency, market)
    def diff(quantity, cost):
        return service._build_position_diff([position(quantity, cost)], account='test', broker='富途', allow_empty_stock_snapshot=True)
    service = FutuBalanceSyncService(storage)
    holding = Holding(asset_id=asset_id, asset_name='Test', asset_type=asset_type, account='test', broker='富途', quantity=Decimal('2'), avg_cost=Decimal('10.1234'), currency=currency)
    storage.upsert_holdings_bulk([holding], mode='replace')
    items, replacements = diff(2, Decimal('10.1234'))
    assert items[0].action == 'unchanged'
    assert replacements == []
    for qty, cost in [(3, Decimal('10.1234')), (3, Decimal('10.1244')), (3, Decimal('0')), (0, None)]:
        items, replacements = diff(qty, cost)
        assert len(replacements) == 1
        assert replacements[0].exact_avg_cost == cost
        assert replacements[0]._avg_cost_from_float is False
        json.dumps([item.__dict__ for item in items])
        storage.upsert_holdings_bulk(replacements, mode='replace')
        actual = storage.get_holdings_fresh(account='test', include_empty=True)[0]
        assert actual.exact_avg_cost == cost
        assert diff(qty, cost)[1] == []
        if qty and cost == Decimal('10.1244'):
            comparison = FutuSyncReconciler(storage, wait=lambda _: None)._read_and_compare(
                SimpleNamespace(positions=[position(qty, Decimal('10.1234'))], mmf=0), account='test', broker='富途')
            assert comparison['pm.cost_basis']['status'] == 'untrusted'
    # A low-digit mismatch must remain visible in cost reconciliation.
    snapshot = SimpleNamespace(positions=[position(0, None)], mmf=0)
    reconciler = FutuSyncReconciler(storage, wait=lambda _: None)
    # Direct position path; missing aggregate cash is intentionally irrelevant.
    assert reconciler._read_and_compare(snapshot, account='test', broker='富途')['pm.cost_basis']['status'] == 'trusted'


@pytest.mark.parametrize('cost', [Decimal('123456789.12345671'), Decimal('999999999.12345678')])
def test_unrepresentable_cost_rejected_before_feishu_write_but_sqlite_keeps_text(precision_storage, cost):
    storage = precision_storage
    position = FutuPositionSnapshot('TEST', 'Test', 'STOCK', Decimal('2'), cost, 'USD', 'US')
    service = FutuBalanceSyncService(storage)
    _, replacements = service._build_position_diff([position], account='test', broker='富途', allow_empty_stock_snapshot=True)
    assert replacements[0].exact_avg_cost == cost
    holding = replacements[0]
    if isinstance(storage, FeishuStorage):
        with pytest.raises(ValueError, match='float wire representation'):
            storage.upsert_holdings_bulk([holding], mode='replace')
        assert storage.client.writes == 0
    else:
        storage.upsert_holdings_bulk([holding], mode='replace')
        assert storage.get_holdings_fresh(account='test')[0].exact_avg_cost == cost


@pytest.mark.parametrize('cost', [Decimal(value) for value in (
    '10.12', '2.50', '0', '10.1234', '1.2345678901234', '0.123456',
    '2.3456', '3.4567', '4.5678', '5.6789', '6.7891', '7.8912', '8.9123', '9.1234',
)])
def test_snapshot_cost_plan_wire_and_readback_keep_precision(cost):
    snapshot = HoldingSnapshot(as_of='2026-12-16', account='test', asset_id='TEST', asset_name='Test', broker='富途', quantity=1, currency='USD', price=20, cny_price=140, market_value_cny=140, avg_cost=cost, dedup_key='test')
    projected = SnapshotsRepository.project_holding_snapshot(snapshot)
    assert projected.exact_avg_cost == cost
    wire = SnapshotsRepository._snapshot_fields(projected)
    assert Decimal(str(wire['avg_cost'])) == cost
    assert HoldingSnapshot(**wire).exact_avg_cost == cost

@pytest.mark.parametrize('path', ['upsert', 'patch', 'replace_holding', 'replace_target', 'bulk_additive', 'bulk_replace'])
@pytest.mark.parametrize('cost', [Decimal('10.1234'), Decimal('10.1244')])
def test_all_feishu_wire_write_paths_keep_exact_cost(path, cost, tmp_path, monkeypatch):
    from src.domain.holding_mutations import HoldingPatch, HoldingTarget
    monkeypatch.setenv('PM_DATA_DIR', str(tmp_path))
    storage = FeishuStorage(client=MemoryFeishu())
    target = Holding(asset_id='TEST', asset_name='Test', asset_type='us_stock', account='test', broker='富途', quantity=Decimal('2'), avg_cost=cost, currency='USD')
    if path == 'upsert':
        storage.upsert_holding(target)
    elif path == 'patch':
        initial = target.model_copy(update={'avg_cost': Decimal('1.23')})
        base = storage.upsert_holding(initial)
        storage.apply_holding_patch(HoldingPatch.from_base(base, avg_cost=cost))
    elif path == 'replace_holding':
        storage.replace_holding(target)
    elif path == 'replace_target':
        storage.replace_holding(HoldingTarget.from_holdings(base=None, target=target, owned_fields={'asset_name', 'asset_type', 'quantity', 'currency', 'avg_cost'}))
    else:
        storage.upsert_holdings_bulk([target], mode='additive' if path == 'bulk_additive' else 'replace')
    assert storage.get_holdings_fresh(account='test')[0].exact_avg_cost == cost


def test_snapshot_server_cost_truncation_fails_fresh_exact_readback(tmp_path, monkeypatch):
    """Offline server truncation must never be accepted as exact snapshot proof."""
    from src.app.snapshot_service import SnapshotService
    from src.domain.snapshot_contracts import SnapshotExactSetPlan, SnapshotSetActions, SnapshotSetConflictError
    monkeypatch.setenv('PM_DATA_DIR', str(tmp_path))
    client = MemoryFeishu()
    original_create = client.create_record
    def truncate_cost(table, fields):
        assert table == 'holdings_snapshot'
        assert fields['avg_cost'] == 10.1234
        return original_create(table, {**fields, 'avg_cost': 10.12})
    client.create_record = truncate_cost
    storage = FeishuStorage(client=client)
    desired = HoldingSnapshot(as_of='2026-12-16', account='test', asset_id='TEST', asset_name='Test', broker='富途', quantity=1, currency='USD', price=20, cny_price=140, market_value_cny=140, avg_cost=Decimal('10.1234'), dedup_key='test:2026-12-16:富途:TEST')
    plan = SnapshotExactSetPlan.build(account='test', as_of=desired.as_of,
        target_digest='0' * 64, before=(), desired=(desired,))
    storage.apply_holding_snapshot_actions(actions=SnapshotSetActions(
        creates=(desired,), updates=(), deletes=(), unchanged=0), current=())
    readback = storage.list_holding_snapshots_fresh(account='test', as_of=desired.as_of)
    assert client.writes == 1
    assert readback[0].exact_avg_cost == Decimal('10.12')
    with pytest.raises((RuntimeError, SnapshotSetConflictError)):
        SnapshotService._assert_exact_readback(plan, readback)
