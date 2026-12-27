"""Only a positive source observation can prove today's market session."""
from dataclasses import replace
from datetime import timedelta

import pytest

from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage
from qmt_rpyc.contracts.market import DailyBarsQuery, TradingDatesRequest
from qmt_rpyc.market_time import market_day
from qmt_rpyc.storage.policy import Freshness
from qmt_rpyc.storage.repository import Partition
from qmt_rpyc.storage.service import PersistentData

from tests.storage_test_helpers import END, NOW, START, bar, setup

TODAY = market_day(NOW)
YESTERDAY = TODAY - timedelta(days=1)
SESSION = TradingDatesRequest('SH', TODAY, TODAY)


@pytest.fixture
def market(setup):
    source, _, data, now = setup
    source.rows += (bar(YESTERDAY), bar(TODAY))
    data.evidence = BigQmtCoverage(source, clock=lambda: now[0])
    return source, data, now


@pytest.mark.parametrize('seed_history', [False, True])
@pytest.mark.parametrize('end', [None, TODAY])
def test_today_from_whole_window_or_tail_can_complete_verified_history(market, seed_history, end):
    source, data, _ = market
    if seed_history:
        data.trading_dates(TradingDatesRequest('SH', START, YESTERDAY))
    source.calls.clear()
    window = TradingDatesRequest('SH', START, end)
    days = tuple(row.trade_date for row in source.rows)
    assert data.trading_dates(window) == days
    source.fail = True
    assert data.trading_dates(TradingDatesRequest('SH', TODAY)) == (TODAY,)
    assert data.trading_dates(window) == days
    assert data.trading_dates(TradingDatesRequest('SH', count=3)) == days[-3:]
    assert source.calls == [('calendar', SESSION if seed_history else replace(window, end=TODAY))]
    stored = data.read(Partition('trading_dates', 'SH'), START, TODAY, 'trading_dates')
    assert stored.rows == days[:-1]
    assert stored.coverage == ((START, YESTERDAY),)


def test_session_is_local_to_one_market_instance_and_shanghai_date(market):
    source, data, now = market
    assert data.trading_dates(SESSION) == (TODAY,)
    source.fail = True
    assert data.trading_dates(TradingDatesRequest('SH', count=1)) == (TODAY,)
    with pytest.raises(ProviderError):
        data.trading_dates(replace(SESSION, market='SZ'))
    restarted = PersistentData(source.providers(), data.repository, data.policies, clock=lambda: now[0])
    with pytest.raises(ProviderError):
        restarted.trading_dates(SESSION)
    now[0] = NOW.replace(hour=16)  # Shanghai midnight, same UTC date.
    with pytest.raises(ProviderError):
        data.trading_dates(TradingDatesRequest('SH', count=1))
    with pytest.raises(ProviderError):
        data.trading_dates(SESSION)


def test_session_cannot_bridge_a_gap_or_infer_an_open_beginning(market):
    source, data, _ = market
    data.trading_dates(TradingDatesRequest('SH', START, END))
    data.trading_dates(TradingDatesRequest('SH', YESTERDAY, TODAY))
    source.fail = True
    assert data.trading_dates(TradingDatesRequest('SH', count=2)) == (YESTERDAY, TODAY)
    # No coverage for the intervening weekend, even though both sides are known.
    for query in (TradingDatesRequest('SH', count=3), TradingDatesRequest('SH', START, TODAY),
                  TradingDatesRequest('SH')):
        with pytest.raises(ProviderError):
            data.trading_dates(query)


def test_confirmed_today_only_reads_the_historical_window_on_a_gap(market):
    source, data, _ = market
    data.trading_dates(TradingDatesRequest('SH', YESTERDAY, TODAY))
    source.calls.clear()
    window = TradingDatesRequest('SH', START, TODAY)
    assert data.trading_dates(window) == tuple(row.trade_date for row in source.rows)
    assert source.calls == [('calendar', replace(window, end=YESTERDAY))]


def test_confirmed_today_does_not_prove_an_empty_historical_response(market):
    source, data, _ = market
    source.rows = (bar(TODAY),)
    data.trading_dates(SESSION)
    window = TradingDatesRequest('SH', YESTERDAY, TODAY)
    assert data.trading_dates(window) == (TODAY,)
    source.fail = True
    with pytest.raises(ProviderError):
        data.trading_dates(window)


def test_count_shortfall_scans_history_once_and_keeps_source_count(market, monkeypatch):
    source, data, _ = market
    source.rows = source.rows[-3:]
    data.trading_dates(TradingDatesRequest('SH', YESTERDAY, TODAY))
    source.calls.clear()
    reads = []
    original = data.repository.read

    def read(partition, start, end, *args):
        reads.append((start, end))
        return original(partition, start, end, *args)

    monkeypatch.setattr(data.repository, 'read', read)
    query = TradingDatesRequest('SH', end=TODAY, count=3)
    assert data.trading_dates(query) == tuple(row.trade_date for row in source.rows)
    assert source.calls == [('calendar', query)]
    assert len(reads) == 1


def test_empty_session_and_errors_do_not_become_hits_and_refresh_can_retract_today(market):
    source, data, _ = market
    source.rows = source.rows[:-1]
    assert data.trading_dates(SESSION) == ()
    source.fail = True
    with pytest.raises(ProviderError):
        data.trading_dates(SESSION)
    source.fail = False
    source.rows += (bar(TODAY),)
    assert data.trading_dates(SESSION) == (TODAY,)
    source.fail = True
    with pytest.raises(ProviderError):
        data.trading_dates(replace(SESSION, refresh=True))
    source.fail = False
    assert data.trading_dates(replace(SESSION, refresh=True)) == (TODAY,)
    source.rows = source.rows[:-1]
    assert data.trading_dates(TradingDatesRequest('SH', YESTERDAY, TODAY, refresh=True)) == (YESTERDAY,)
    assert data.trading_dates(SESSION) == ()


def test_history_and_today_have_independent_ttl_and_hits_do_not_renew_them(market):
    source, data, now = market
    data.policies = dict(data.policies, trading_dates=Freshness('ttl', 60))
    data.trading_dates(TradingDatesRequest('SH', START, YESTERDAY))
    now[0] += timedelta(seconds=30)
    data.trading_dates(SESSION)
    source.fail = True
    now[0] += timedelta(seconds=30)
    with pytest.raises(ProviderError):
        data.trading_dates(TradingDatesRequest('SH', YESTERDAY, TODAY))
    assert data.trading_dates(SESSION) == (TODAY,)
    now[0] += timedelta(seconds=30)
    with pytest.raises(ProviderError):
        data.trading_dates(SESSION)


@pytest.mark.parametrize('cross_midnight', [False, True])
def test_delayed_bar_read_cannot_replace_a_newer_session_or_shorten_its_ttl(market, cross_midnight):
    source, data, now = market
    data.policies = dict(data.policies, trading_dates=Freshness('ttl', 60))
    if cross_midnight:
        now[0] = NOW.replace(hour=15, minute=59, second=59)
        source.rows += (bar(TODAY + timedelta(days=1)),)
    original = source.get_daily_bars

    def delayed(request):
        result = original(request)
        now[0] += timedelta(seconds=30)
        day = market_day(now[0])
        assert data.trading_dates(TradingDatesRequest('SH', day)) == (day,)
        return result

    source.get_daily_bars = delayed
    data.daily_bars(DailyBarsQuery(('600000.SH',), TODAY, TODAY)).require_all()
    now[0] += timedelta(seconds=30)
    source.fail = True
    day = market_day(now[0])
    assert data.trading_dates(TradingDatesRequest('SH', day)) == (day,)


def test_delayed_bar_read_cannot_restore_a_retracted_session(market):
    source, data, now = market
    original = source.get_daily_bars

    def delayed(request):
        result = original(request)
        now[0] += timedelta(seconds=1)
        assert data.trading_dates(SESSION) == (TODAY,)
        source.rows = ()
        assert data.trading_dates(replace(SESSION, refresh=True)) == ()
        source.rows = (bar(TODAY),)
        return result

    source.get_daily_bars = delayed
    data.daily_bars(DailyBarsQuery(('600000.SH',), TODAY, TODAY)).require_all()
    source.fail = True
    with pytest.raises(ProviderError):
        data.trading_dates(SESSION)


def test_known_session_does_not_cache_live_daily_prices(market):
    source, data, _ = market
    code = '600000.SH'
    request = DailyBarsQuery((code,), TODAY, TODAY)
    assert data.daily_bars(request).require_all()[code].rows == (bar(TODAY),)
    source.rows = (bar(TODAY, 12.),)
    assert data.daily_bars(request).require_all()[code].rows == source.rows
    assert [name for name, _ in source.calls].count('calendar') == 1
    assert [name for name, _ in source.calls].count('bars') == 2
