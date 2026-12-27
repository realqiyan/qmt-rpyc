"""A market calendar can start later than QMT's real bars or change after caching."""
from dataclasses import replace
from datetime import date, timedelta

import pytest

from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage
from qmt_rpyc.contracts.common import BatchResult, Success
from qmt_rpyc.contracts.instruments import KnownDate
from qmt_rpyc.contracts.market import DailyBarsQuery, DailyBarSeries, TradingDatesRequest
from qmt_rpyc.contracts.reference import DividendEvent
from qmt_rpyc.storage.adjustment import midnight
from qmt_rpyc.storage.policy import Freshness
from qmt_rpyc.storage.repository import Partition
from qmt_rpyc.storage.service import PersistentData

from tests.fixtures import service
from tests.storage_test_helpers import START, END, bar, setup

CODE = '600000.SH'


@pytest.fixture
def market(setup):
    source, repo, data, now = setup
    provider = PersistentData(source.providers(), repo, data.policies, clock=lambda: now[0],
                              evidence=BigQmtCoverage(source, clock=lambda: now[0]))
    return source, provider, now


def test_empty_raw_window_and_empty_calendar_do_not_prove_no_filled_bars(market):
    source, data, _ = market
    source.rows = ()
    halted = replace(bar(START), volume=0, turnover=0., source_suspension_flag=1)

    def read(request):
        source.record('bars', request)
        series = DailyBarSeries((halted,) if request.fill_data else (), request.adjustment)
        return BatchResult((Success(CODE, series),))

    source.get_daily_bars = read
    query = DailyBarsQuery((CODE,), START, START)
    assert data.daily_bars(query).require_all()[CODE].rows == (halted,)
    assert data.daily_bars(replace(query, fill_data=False)).require_all()[CODE].rows == ()
    cutoff = replace(query, adjustment='front_ratio', event_cutoff=END)
    assert data.daily_bars(cutoff).items[0].status == 'error'


@pytest.mark.parametrize('remaining', [(), ('20260918',)])
@pytest.mark.parametrize('count', [None, 2])
def test_partial_calendar_cannot_hide_real_bars(service, setup, remaining, count):
    _, repo, data, now = setup
    source = service._dispatcher.providers
    context = service._synthetic_context
    context.get_trading_dates = lambda *args: list(remaining)
    provider = PersistentData(source, repo, data.policies, clock=lambda: now[0],
                              evidence=BigQmtCoverage(source.market, clock=lambda: now[0]))
    start, end = date(2026, 9, 17), date(2026, 9, 18)
    query = DailyBarsQuery((CODE,), None if count else start, end, count=count)
    expected = source.market.get_daily_bars(query).require_all()[CODE]
    assert len(expected.rows) == 2
    assert provider.daily_bars(query).require_all()[CODE] == expected
    assert not repo.read(Partition('daily_bars', CODE), start, end, Freshness('forever'), now[0]).coverage


@pytest.mark.parametrize('count', [None, 2])
def test_cutoff_can_use_verified_unadjusted_fill_dates_without_caching_them(market, count):
    source, data, now = market
    halt = START + timedelta(days=1)
    last = halt + timedelta(days=1)
    source.rows = (bar(START, 10.), bar(last, 5.))
    source.events = (DividendEvent(halt, now[0], 2., 0., 0., 0., 0., 0., 0.),
                     DividendEvent(END, now[0] + timedelta(seconds=1), 3., 0., 0., 0., 0., 0., 0.))
    source.get_trading_dates = lambda request: (last,)
    original = source.get_daily_bars
    def read(request):
        result = original(request)
        if not request.fill_data:
            return result
        first, final = source.rows
        filled = replace(first, trade_date=halt, previous_close=0., source_time=midnight(halt),
                         volume=0, turnover=0., source_suspension_flag=1)
        item = result.items[0]
        return replace(result, items=(replace(item, value=replace(item.value, rows=(first, filled, final))),))
    source.get_daily_bars = read
    query = DailyBarsQuery((CODE,), None if count else START, last, count=count,
                           adjustment='front_ratio', event_cutoff=last)
    rows = data.daily_bars(query).require_all()[CODE].rows
    assert [r.trade_date for r in rows] == ([halt, last] if count else [START, halt, last])
    assert all(row.close == 5. for row in rows)
    assert rows[-2].source_suspension_flag == 1
    requests = [req for name, req in source.calls if name == 'bars']
    assert requests == [replace(query, adjustment='none', fill_data=False, event_cutoff=None),
                        DailyBarsQuery((CODE,), START, last)]
    cached = data.read(Partition('daily_bars', CODE), START, last, 'daily_bars')
    assert not cached.coverage and cached.rows == source.rows
    assert data.trading_dates(TradingDatesRequest('SH', START, last)) == (last,)


def test_incomplete_calendar_never_substitutes_latest_adjustment_for_cutoff(market):
    source, data, _ = market
    source.get_trading_dates = lambda request: (END,)
    original = source.get_daily_bars
    def changed(request):
        if request.fill_data:
            source.rows = source.rows[1:]
        return original(request)
    source.get_daily_bars = changed
    query = DailyBarsQuery((CODE,), START, END, adjustment='front_ratio', event_cutoff=END)
    item = data.daily_bars(query).items[0]
    assert item.status == 'error' and 'event_cutoff' in item.error.message
    assert all(req.adjustment == 'none' for name, req in source.calls if name == 'bars')


@pytest.mark.parametrize('cutoff', [None, END])
def test_unavailable_calendar_is_not_refetched_to_establish_coverage(market, cutoff):
    source, data, _ = market
    attempts = []

    def transient(request):
        attempts.append(request)
        if len(attempts) == 1:
            raise ProviderError('SOURCE_ERROR', 'market.get_trading_dates', 'temporary failure')
        return tuple(row.trade_date for row in source.rows)

    source.get_trading_dates = transient
    query = DailyBarsQuery((CODE,), START, END, refresh=True, adjustment='front_ratio', event_cutoff=cutoff)
    result = data.daily_bars(query).require_all()[CODE]
    assert result.rows == source.rows
    assert len(attempts) == 1
    assert not data.read(Partition('daily_bars', CODE), START, END, 'daily_bars').coverage
    calls = [req for name, req in source.calls if name == 'bars']
    assert [req.fill_data for req in calls] == [False, True]
    assert calls[-1].adjustment == ('none' if cutoff else 'front_ratio')


@pytest.mark.parametrize('fill', [False, True])
@pytest.mark.parametrize('count', [None, 1])
def test_corrected_calendar_supersedes_existing_proof(market, fill, count):
    source, data, _ = market
    original = source.rows
    source.rows = original[:-1]
    window = DailyBarsQuery((CODE,), START, END, fill_data=fill)
    assert data.daily_bars(window).require_all()[CODE].rows == original[:-1]
    source.rows = original
    data.trading_dates(TradingDatesRequest('SH', START, END, refresh=True))
    query = replace(window, start=None, count=count) if count else window
    source.fail = True
    assert data.daily_bars(query).items[0].status == 'error'
    source.fail = False
    assert data.daily_bars(query).require_all()[CODE].rows == (original[-1:] if count else original)
    source.fail = True
    assert data.daily_bars(query).require_all()[CODE].rows == (original[-1:] if count else original)


def test_changed_calendar_after_expiry_cannot_create_a_false_halt(market):
    source, data, now = market
    data.policies = dict(data.policies, trading_dates=Freshness('day'))
    original = source.rows
    source.rows = original[:-1]
    query = DailyBarsQuery((CODE,), START, END)
    assert data.daily_bars(query).require_all()[CODE].rows == original[:-1]
    now[0] += timedelta(days=1)
    source.rows = original
    actual = data.daily_bars(replace(query, start=None, count=1)).require_all()[CODE].rows
    assert actual == original[-1:]


def test_partially_refreshed_calendar_changes_raw_count_suffix(market):
    source, data, now = market
    data.policies = dict(data.policies, trading_dates=Freshness('day'))
    original = source.rows
    source.rows = original[:-1]
    data.daily_bars(DailyBarsQuery((CODE,), START, END, fill_data=False)).require_all()
    now[0] += timedelta(days=1)
    source.rows = original
    data.trading_dates(TradingDatesRequest('SH', END, END, refresh=True))
    query = DailyBarsQuery((CODE,), count=1, end=END, fill_data=False)
    assert data.daily_bars(query).require_all()[CODE].rows == original[-1:]


def test_ordinary_batch_rechecks_calendar_ttl_at_each_security_start(market):
    source, data, now = market
    data.workers = 1
    data.policies = dict(data.policies, trading_dates=Freshness('ttl', 60))
    days = tuple(row.trade_date for row in source.rows)
    source.rows = source.rows[:-1]
    data.trading_dates(TradingDatesRequest('SH', START, END))
    now[0] += timedelta(seconds=59)
    source.get_trading_dates = lambda request: days
    original = source.get_daily_bars

    def slow_read(request):
        now[0] += timedelta(seconds=2)
        return original(request)

    source.get_daily_bars = slow_read
    second = '600001.SH'
    results = data.daily_bars(DailyBarsQuery((CODE, second), START, END)).require_all()
    assert results[CODE].rows == source.rows
    assert results[second].rows[-1].trade_date == END
    assert results[second].rows[-1].source_suspension_flag == 1
    assert not data.read(Partition('daily_bars', second), START, END, 'daily_bars').coverage


def test_wider_calendar_read_supersedes_earlier_narrow_hit_in_same_batch(market):
    source, data, _ = market
    data.workers = 1
    narrow_start = START + timedelta(days=1)
    codes = (CODE, '600001.SH', '600002.SH')
    details = source.get_details

    def different_listing_dates(request):
        result = details(request)
        return BatchResult(tuple(
            item if item.code == codes[1] else
            replace(item, value=replace(item.value, listed_date=KnownDate(narrow_start)))
            for item in result.items
        ))

    source.get_details = different_listing_dates
    dates = tuple(row.trade_date for row in source.rows)
    source.rows = source.rows[:-1]
    data.trading_dates(TradingDatesRequest('SH', narrow_start, END))
    source.get_trading_dates = lambda request: dates
    result = data.daily_bars(DailyBarsQuery(codes, START, END)).require_all()
    assert result[CODE].rows == source.rows[1:]
    assert result[codes[2]].rows == result[codes[1]].rows[1:]
    assert result[codes[2]].rows[-1].source_suspension_flag == 1
    assert not data.read(Partition('daily_bars', codes[2]), narrow_start, END, 'daily_bars').coverage


@pytest.mark.parametrize('fill', [True, False])
def test_forced_batch_reuses_one_calendar_per_market_within_each_call(market, fill):
    source, data, _ = market
    codes = ('600000.SH', '600001.SH', '000001.SZ', '000002.SZ')
    query = DailyBarsQuery(codes, START, END, refresh=True, fill_data=fill)
    for _ in range(2):
        source.calls.clear()
        assert tuple(data.daily_bars(query).require_all()) == codes
        assert sorted(r.market for name, r in source.calls if name == 'calendar') == ['SH', 'SZ']


def test_daily_refresh_rechecks_dependency_once_and_repairs_coverage(market):
    source, data, _ = market
    original = source.rows
    source.rows = original[:-1]
    query = DailyBarsQuery((CODE,), START, END)
    data.daily_bars(query).require_all()
    source.rows = original
    source.calls.clear()
    assert data.daily_bars(replace(query, refresh=True)).require_all()[CODE].rows == original
    assert [name for name, _ in source.calls].count('calendar') == 1
    source.fail = True
    assert data.daily_bars(query).require_all()[CODE].rows == original


def test_new_calendar_session_in_history_does_not_get_lost_when_splicing_today(market):
    source, data, now = market
    days = [START, END, now[0].date() - timedelta(days=1), now[0].date()]
    source.rows = (bar(START),)
    data.daily_bars(DailyBarsQuery((CODE,), START, END)).require_all()
    source.rows = tuple(bar(day) for day in days)
    # A different security's wider query updates the shared market calendar.
    data.daily_bars(DailyBarsQuery(('600001.SH',), START, days[-2])).require_all()
    query = DailyBarsQuery((CODE,), count=3)
    assert data.daily_bars(query).require_all()[CODE].rows == source.rows[-3:]
