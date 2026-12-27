"""Authenticated persistent cache diagnostics, with a local synthetic bridge."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage
from qmt_rpyc.client.debug import DebugClient, DebugError
from qmt_rpyc.contracts.common import CachedCodesRequest
from qmt_rpyc.contracts.errors import QmtAuthError
from qmt_rpyc.contracts.financials import FinancialQuery
from qmt_rpyc.contracts.market import DailyBarsQuery, TradingDatesRequest
from qmt_rpyc.contracts.options import ExpiryDatesRequest
from qmt_rpyc.contracts.reference import DividendQuery
from qmt_rpyc.server.main import start_server
from qmt_rpyc.storage.policy import StorageConfig
from qmt_rpyc.storage.repository import Partition, Repository, Write
from qmt_rpyc.storage.service import PersistentData
from qmt_rpyc.storage.stats import CacheStats
from qmt_rpyc.transport.codec import dumps
from tests.fixtures import service
from tests.test_main import _config


TARGET = 'bridge.cache_stats'
YESTERDAY, TODAY = date(2026, 9, 17), date(2026, 9, 18)


@pytest.fixture
def cache(service, tmp_path):
    source = service._dispatcher.providers
    now = [datetime(2026, 9, 18, 1, tzinfo=timezone.utc)]
    source.options.market_date = source.market.market_date = lambda: now[0].date()
    config = StorageConfig.from_config({}, tmp_path)
    with closing(Repository(config.path, config.source_scope)) as repo:
        stats = CacheStats()
        data = PersistentData(source, repo, config.policies, clock=lambda: now[0], stats=stats,
                              evidence=BigQmtCoverage(source.market, clock=lambda: now[0]))
        yield data, now, lambda name: stats.snapshot(repo)['datasets'][name]


def test_detail_batches_distinguish_partial_expired_and_forced_reads(cache):
    data, now, counts = cache
    one = CachedCodesRequest(('600000.SH',))
    both = CachedCodesRequest(('600000.SH', '000001.SZ'))
    for query in (one, both, both, replace(both, refresh=True)):
        data.details(query).require_all()
    now[0] += timedelta(days=1)
    data.details(both).require_all()
    info = counts('instruments')
    assert (info['hits'], info['partial_hits'], info['misses']) == (1, 1, 3)
    assert info['hit_rate'] == 0.2
    assert counts('daily_bars')['hit_rate'] is None
    assert info['source_reasons'] == {'missing': 2, 'refresh': 1, 'expired': 1}


def test_option_expiry_reusing_all_terms_skips_a_contract_source_count(cache):
    data, _, counts = cache
    contract = CachedCodesRequest(('10000001.SHO',))
    data.details(contract, contracts=True).require_all()
    expiry = ExpiryDatesRequest('510050.SH')
    assert data.expiry_dates(expiry) == data.expiry_dates(expiry)
    for name in ('option_expiry_dates', 'option_contracts'):
        info = counts(name)
        assert (info['hits'], info['misses']) == (1, 1)
        assert info['source_reasons'] == {'missing': 1}
    data.details(replace(contract, refresh=True), contracts=True).require_all()
    assert counts('option_contracts')['hits'] == 1


def test_calendar_counts_whole_lookup_once_for_live_and_cached_tails(cache):
    data, _, counts = cache
    query = TradingDatesRequest('SH', YESTERDAY, TODAY)
    assert data.trading_dates(replace(query, end=YESTERDAY)) == (YESTERDAY,)
    assert data.trading_dates(query) == (YESTERDAY, TODAY)
    assert data.trading_dates(query) == (YESTERDAY, TODAY)
    assert data.trading_dates(TradingDatesRequest('SH', count=2)) == (YESTERDAY, TODAY)
    assert data.trading_dates(TradingDatesRequest('SH', count=1)) == (TODAY,)
    info = counts('trading_dates')
    assert (info['hits'], info['partial_hits'], info['misses']) == (3, 1, 1)
    assert info['source_reasons'] == {'missing': 1, 'live': 1}


def test_dividend_state_expiry_leaves_historical_coverage_valid(cache):
    data, now, counts = cache
    query = DividendQuery('600000.SH')
    data.dividends(query)
    now[0] += timedelta(days=1)
    data.dividends(replace(query, end=YESTERDAY))
    data.dividends(query)
    info = counts('dividend_events')
    assert (info['hits'], info['misses']) == (1, 2)
    assert info['source_reasons'] == {'missing': 1, 'expired': 1}


def test_financial_observations_are_not_counted_as_hits(cache):
    data, _, counts = cache
    query = FinancialQuery(('600000.SH',), tables=('Balance', 'Income'))
    data.financials(query).require_all()
    data.financials(query).require_all()
    info = counts('financials')
    assert (info['hits'], info['misses']) == (0, 2)
    assert info['source_reasons'] == {'missing': 1, 'coverage': 1}


@pytest.fixture
def serve(service, tmp_path, monkeypatch):
    cm = service._connection_mgr
    monkeypatch.setattr(cm, 'start', lambda: None)
    monkeypatch.setattr('qmt_rpyc.adapters.bigqmt.connection.ConnectionManager', lambda **kwargs: cm)

    def run(check, **config):
        class Server:
            def __init__(self, service, **kwargs):
                self.rpc = service()

            def start(self):
                self.rpc.on_connect(SimpleNamespace(_config={'credentials': {'authenticated': True}}))
                root = SimpleNamespace(debug=self.rpc.exposed_debug)
                check(self.rpc, DebugClient(SimpleNamespace(root=root)))

            def close(self):
                self.rpc.on_disconnect(None)

        monkeypatch.setattr('rpyc.utils.server.ThreadedServer', Server)
        assert start_server(_config(cache_path=tmp_path / 'private.sqlite', **config)) == 0
    return run


@pytest.mark.parametrize('config', [dict(debug=False), dict(debug=True, auth_key=None, allow_insecure=True)])
def test_stats_require_both_debug_and_authentication(serve, config, monkeypatch):
    monkeypatch.setattr(Repository, 'statistics', lambda self: pytest.fail('unexpected database scan'))

    def check(rpc, client):
        with pytest.raises(DebugError) as error:
            client.call(TARGET)
        assert error.value.outcome == 'not_executed'
        if config['debug']:
            assert TARGET not in client.describe()['bridge_targets']
        else:
            assert error.value.error['type'] == 'DEBUG_DISABLED'

    serve(check, **config)


def test_stats_are_local_aggregate_only_and_scan_on_demand(serve, service, monkeypatch):
    scans = []
    statistics = Repository.statistics

    def counted(repo):
        scans.append(repo.path)
        return statistics(repo)

    monkeypatch.setattr(Repository, 'statistics', counted)

    def check(rpc, client):
        with pytest.raises(QmtAuthError):
            type(rpc)().exposed_debug(dumps(dict(action='call', target=TARGET)))
        assert TARGET in client.describe()['bridge_targets']
        instruments = rpc._dispatcher.providers.instruments
        for refresh in (False, False, True):
            instruments.get_details(CachedCodesRequest(('600000.SH',), refresh=refresh)).require_all()
        monkeypatch.setattr(service._connection_mgr.transport, 'request',
                            lambda *a, **kw: pytest.fail('diagnostics reached the bridge'))
        assert client.describe(TARGET)['call_allowed']
        with pytest.raises(DebugError) as error:
            client.call(TARGET, kwargs={'codes': ['600000.SH']})
        assert error.value.outcome == 'not_executed'
        assert not scans
        snapshot = client.call(TARGET)
        assert len(scans) == 1
        for private in ('600000.SH', 'ACC1', _config()['auth_key'], scans[0].name, str(scans[0].parent)):
            assert private not in dumps(snapshot)
        counts = snapshot['datasets']['instruments']
        assert counts['requests'] == 3
        assert counts['request_time_ms'] >= counts['source_time_ms'] > 0
        assert (counts['hits'], counts['partial_hits'], counts['misses']) == (1, 0, 2)
        assert counts['source_calls'] == 2
        assert counts['source_reasons'] == {'missing': 1, 'refresh': 1}
        assert snapshot['sqlite']['rows']['instruments'] == 1

    serve(check, debug=True, qmt_account_id='ACC1')


def test_request_timing_counts_a_batch_once_excluding_internal_dependencies(serve):
    def check(rpc, client):
        query = DailyBarsQuery(('600000.SH', '000001.SZ'), date(2026, 9, 17), date(2026, 9, 18))
        rpc._dispatcher.providers.market.get_daily_bars(query).require_all()
        snapshot = client.call(TARGET)
        counts = snapshot['datasets']
        assert counts['daily_bars']['requests'] == 1
        assert counts['daily_bars']['request_time_ms'] > 0
        assert counts['instruments']['requests'] == counts['trading_dates']['requests'] == 0
        assert snapshot['sqlite']['rows']['instruments'] == 2

    serve(check, debug=True)


def test_statistics_count_scoped_rows_and_whole_files(tmp_path):
    path = tmp_path / 'private.sqlite'
    today = date(2026, 9, 18)
    now = datetime(2026, 9, 18, tzinfo=timezone.utc)
    with closing(Repository(path, 'one')) as first, closing(Repository(path, 'two')) as second:
        for repo in (first, second):
            assert repo.write([Write(Partition('trading_dates', 'SH'), (today,), today, today, True, now)])
        info = first.statistics()
        assert info['available']
        assert info['database_bytes'] == path.stat().st_size
        assert info['wal_bytes'] == Path(str(path) + '-wal').stat().st_size
        assert info['rows']['trading_dates'] == sum(info['rows'].values()) == 1


def test_unavailable_statistics_leak_no_error_and_do_not_degrade_health(tmp_path, monkeypatch):
    with closing(Repository(tmp_path / 'private.sqlite', 'scope')) as repo:
        def denied():
            raise PermissionError(str(repo.path))

        before = repo.health()
        monkeypatch.setattr(repo, 'connection', denied)
        assert repo.statistics() == {'available': False}
        assert repo.health() == before


def test_completed_source_attempts_are_counted_concurrently_including_failures(tmp_path):
    stats = CacheStats()

    def run(_):
        stats.lookup('daily_bars', 'partial_hit')
        with stats.source('daily_bars', 'coverage'):
            stats.duplicates('daily_bars', 2)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(run, range(200)))
    with closing(Repository(tmp_path / 'private.sqlite', 'scope')) as repo:
        earlier = stats.snapshot(repo)
        with pytest.raises(RuntimeError), stats.source('daily_bars', 'live'):
            raise RuntimeError('private error')
        later = stats.snapshot(repo)
    assert earlier['datasets']['daily_bars']['source_reasons'] == {'coverage': 200}
    counts = later['datasets']['daily_bars']
    assert counts['partial_hits'] == 200
    assert counts['duplicate_rows'] == 400
    assert counts['source_calls'] == 201
    assert counts['source_reasons'] == {'coverage': 200, 'live': 1}
    assert 'private error' not in dumps(later)
