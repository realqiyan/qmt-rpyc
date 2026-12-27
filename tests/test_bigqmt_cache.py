from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date
from threading import Event

import pytest

from qmt_rpyc.adapters.bigqmt.cache import DiscoveryCache
from qmt_rpyc.adapters.bigqmt.options import OptionsAdapter
from qmt_rpyc.adapters.bigqmt.instruments import InstrumentsAdapter
from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.contracts.common import EmptyRequest
from qmt_rpyc.contracts.options import ExpiryDatesRequest, OptionChainRequest
from tests.test_bigqmt_options import Reader


def test_expiry_and_chain_share_discovery_until_ttl_date_or_epoch_changes():
    now = [0]
    day = [date(2026, 9, 28)]
    epoch = ['first']
    reader = Reader()
    reader.cache_token = lambda: epoch[0]
    calls = []
    original = reader.get_option_details
    reader.get_option_details = lambda codes: calls.append(tuple(codes)) or original(codes)
    cache = DiscoveryCache(ttl=300, clock=lambda: now[0])
    provider = OptionsAdapter(reader, market_date=lambda: day[0], cache=cache)
    query = ExpiryDatesRequest('510050.SH')
    provider.get_expiry_dates(query)
    provider.get_option_chain(OptionChainRequest('510050.SH', date(2026, 12, 23)))
    assert len(calls) == 1
    now[0] = 300
    provider.get_expiry_dates(query)
    assert len(calls) == 2
    day[0] = date(2026, 9, 29)
    provider.get_expiry_dates(query)
    epoch[0] = 'new_bridge'
    provider.get_expiry_dates(query)
    assert len(calls) == 4


def test_fresh_expiries_replace_warm_chain_only_after_success():
    reader = Reader()
    calls = []
    original = reader.get_option_details
    reader.get_option_details = lambda codes: calls.append(tuple(codes)) or original(codes)
    provider = OptionsAdapter(reader, market_date=lambda: date(2026, 9, 28))
    refresh = ExpiryDatesRequest('510050.SH', refresh=True)
    chain = OptionChainRequest('510050.SH', date(2026, 10, 28))
    assert provider.get_option_chain(chain).contract_codes == ()

    new_code = '10000004.SHO'
    reader.codes.append(new_code)
    reader.rows[new_code] = dict(reader.rows[reader.codes[0]], InstrumentID='10000004', ExpireDate=20261028)
    assert chain.expiry_date in provider.get_expiry_dates(refresh).dates
    assert provider.get_option_chain(chain).contract_codes == (new_code,)
    assert len(calls) == 2

    reader.rows[new_code]['OptUndlCode'] = 'other'
    with pytest.raises(ValueError, match='underlying mismatch'):
        provider.get_expiry_dates(refresh)
    assert provider.get_option_chain(chain).contract_codes == (new_code,)
    assert len(calls) == 3


def test_fresh_expiries_supersede_inflight_chain():
    reader = Reader()
    entered, release = Event(), Event()
    original = reader.get_option_codes
    def load(underlying):
        codes = list(original(underlying))
        if not entered.is_set():
            entered.set()
            assert release.wait(2)
        return codes
    reader.get_option_codes = load
    provider = OptionsAdapter(reader, market_date=lambda: date(2026, 9, 28))
    chain = OptionChainRequest('510050.SH', date(2026, 12, 23))
    with ThreadPoolExecutor(1) as pool:
        old = pool.submit(provider.get_option_chain, chain)
        assert entered.wait(1)
        reader.codes = []
        try:
            assert provider.get_expiry_dates(ExpiryDatesRequest('510050.SH', refresh=True)).dates == ()
        finally:
            release.set()
        assert old.result().contract_codes
    assert provider.get_option_chain(chain).contract_codes == ()


@pytest.mark.parametrize('saturated', [False, True])
def test_overlapping_forced_reads_share_one_successful_refresh(monkeypatch, saturated):
    entered, joined = Event(), Event()

    class ObservedFuture(Future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout)

    monkeypatch.setattr('qmt_rpyc.adapters.bigqmt.cache.Future', ObservedFuture)
    cache = DiscoveryCache(capacity=1)
    assert cache.get('key', lambda: 'old') == 'old'

    def load():
        entered.set()
        assert joined.wait(2)
        return 'fresh'

    def redundant_load():
        joined.set()
        raise ValueError('second source read failed')

    busy, release = Event(), Event()

    def unrelated():
        busy.set()
        assert release.wait(3)
        return 'other'

    with ThreadPoolExecutor(2) as pool:
        if saturated:
            blocked = pool.submit(cache.get, 'other key', unrelated, refresh=True)
            assert busy.wait(1)
        try:
            first = pool.submit(cache.get, 'key', load, refresh=True)
            assert entered.wait(1)
            assert cache.get('key', redundant_load, refresh=True) == 'fresh'
            assert first.result() == 'fresh'
        finally:
            release.set()
        if saturated:
            assert blocked.result() == 'other'
    assert cache.get('key', redundant_load) == 'fresh'


def test_concurrent_refresh_is_single_flight_and_clear_does_not_repopulate_old_generation():
    cache = DiscoveryCache()
    entered, release = Event(), Event()
    calls = []
    def load():
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return ('value',)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(cache.get, 'key', load)
        assert entered.wait(1)
        second = pool.submit(cache.get, 'key', load)
        release.set()
        assert first.result() == second.result() == ('value',)
    assert len(calls) == 1
    cache.clear()
    entered.clear()
    release.clear()
    with ThreadPoolExecutor(1) as pool:
        active = pool.submit(cache.get, 'key', load)
        assert entered.wait(1)
        cache.clear()
        release.set()
        active.result()
    assert cache.info()['entries'] == 0


def test_failed_refresh_is_not_cached_or_replaced_by_stale_success():
    now = [0]
    cache = DiscoveryCache(ttl=1, capacity=2, clock=lambda: now[0])
    assert cache.get('key', lambda: 'old') == 'old'
    now[0] = 1
    def failure(): raise ValueError('native failure')
    with pytest.raises(ValueError): cache.get('key', failure)
    assert cache.info()['entries'] == 0
    assert cache.get('key', lambda: 'new') == 'new'
    cache.get('second', lambda: 2)
    cache.get('third', lambda: 3)
    assert cache.info()['entries'] == 2


def test_underlying_source_reads_synchronously_without_serving_stale_cache():
    reader = Reader()
    reads = []
    reader.get_option_underlying_map = lambda: reads.append('map') or {'510050.SH': reader.codes}
    original = reader.get_option_details
    reader.get_option_details = lambda codes: reads.append('details') or original(codes)
    reader.cache_token = lambda: 'bridge'
    options = OptionsAdapter(reader, market_date=lambda: date(2026, 9, 28))
    instruments = InstrumentsAdapter(reader, market_date=options.market_date, options=options)
    for _ in range(2):
        assert instruments.list_option_underlyings(EmptyRequest()) == ('510050.SH',)
        options.get_expiry_dates(ExpiryDatesRequest('510050.SH'))
    assert reads == ['map', 'details', 'details', 'map', 'details']
    def disconnected():
        raise ProviderError('NOT_CONNECTED', '', 'unavailable')
    reader.cache_token = disconnected
    reader.get_option_underlying_map = disconnected
    with pytest.raises(ProviderError):
        instruments.list_option_underlyings(EmptyRequest())
    with pytest.raises(ProviderError):
        options.get_expiry_dates(ExpiryDatesRequest('510050.SH'))


def test_fresh_underlying_result_rejects_bridge_change_during_discovery():
    reader = Reader()
    token = ['first']
    reader.cache_token = lambda: token[0]
    def load_map():
        token[0] = 'second'
        return {'510050.SH': reader.codes}
    reader.get_option_underlying_map = load_map
    options = OptionsAdapter(reader, market_date=lambda: date(2026, 9, 28))
    instruments = InstrumentsAdapter(reader, market_date=options.market_date, options=options)
    with pytest.raises(ProviderError, match='bridge changed'):
        instruments.list_option_underlyings(EmptyRequest())
