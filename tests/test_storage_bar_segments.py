"""A missing session is never permanent evidence of suspension or a market holiday."""
from dataclasses import replace
from datetime import timedelta

import pytest

from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage
from qmt_rpyc.contracts.common import BatchResult, Success
from qmt_rpyc.contracts.instruments import KnownDate
from qmt_rpyc.contracts.market import DailyBarsQuery, DailyBarSeries, TradingDatesRequest
from qmt_rpyc.storage.coverage import gaps
from qmt_rpyc.storage.policy import Freshness
from qmt_rpyc.storage.repository import Partition
from qmt_rpyc.storage.service import PersistentData

from tests.storage_test_helpers import START, END, bar, instrument, setup

CODE = '600000.SH'
DAY = timedelta(days=1)
MONDAY = END + 3 * DAY
WEEK = DailyBarsQuery((CODE,), START, END)
PARTITION = Partition('daily_bars', CODE)


@pytest.fixture
def market(setup):
    source, repo, data, now = setup
    source.rows += (bar(MONDAY),)
    sessions = tuple(row.trade_date for row in source.rows)

    def calendar(request):
        source.record('calendar', request)
        days = tuple(d for d in sessions if (not request.start or request.start <= d) and d <= request.end)
        return days[-request.count:] if request.count else days

    source.get_trading_dates = calendar
    data = PersistentData(source.providers(), repo, data.policies, clock=lambda: now[0],
                          evidence=BigQmtCoverage(source, clock=lambda: now[0]))
    return source, data, now


def bar_calls(source):
    return [(r.start, r.end) for name, r in source.calls if name == 'bars']


@pytest.mark.parametrize('fill', [False, True])
@pytest.mark.parametrize('warm_calendar', [False, True])
def test_weekend_extension_does_not_reread_or_renew_proven_prices(market, fill, warm_calendar):
    source, data, now = market
    data.policies = dict(data.policies, daily_bars=Freshness('ttl', 60))
    if warm_calendar:
        data.trading_dates(TradingDatesRequest('SH', START, MONDAY))
    base = replace(WEEK, fill_data=fill)
    expected = data.daily_bars(base).require_all()
    now[0] += timedelta(seconds=30)
    source.calls.clear()
    extended = replace(base, end=MONDAY - DAY)
    assert data.daily_bars(extended).require_all() == expected
    assert bar_calls(source) == [(END + DAY, MONDAY - DAY)]
    source.fail = True
    assert data.daily_bars(extended).require_all() == expected
    now[0] += timedelta(seconds=30)
    assert data.daily_bars(base).items[0].status == 'error'


def test_missing_calendar_must_not_discard_a_real_gap_bar(market):
    source, data, _ = market
    data.trading_dates(TradingDatesRequest('SH', START, MONDAY))
    data.daily_bars(WEEK).require_all()
    extra = bar(END + DAY, 13.)
    source.rows = source.rows[:-1] + (extra,)
    query = replace(WEEK, end=MONDAY - DAY)
    assert data.daily_bars(query).require_all()[CODE].rows == source.rows
    assert gaps(START, query.end, data.read(PARTITION, START, query.end, 'daily_bars').coverage)


def test_empty_unverified_tail_is_not_a_permanent_holiday(market):
    source, data, _ = market
    data.daily_bars(WEEK).require_all()
    source.rows = source.rows[:-1]
    query = replace(WEEK, end=MONDAY, fill_data=False)
    assert data.daily_bars(query).require_all()[CODE].rows == source.rows
    source.rows += (bar(MONDAY, 12.),)
    assert data.daily_bars(query).require_all()[CODE].rows == source.rows


@pytest.mark.parametrize('fill', [False, True])
def test_reuse_real_segments_and_recheck_only_unconfirmed_dates(market, fill):
    source, data, _ = market
    gap = START + 2 * DAY
    source.rows = tuple(row for row in source.rows if row.trade_date != gap)
    query = replace(WEEK, fill_data=fill)
    first = data.daily_bars(query).require_all()
    snapshot = data.read(PARTITION, START, END, 'daily_bars')
    assert gaps(START, END, snapshot.coverage) == ((gap, gap),)
    assert all(row.trade_date != gap for row in snapshot.rows)
    source.calls.clear()
    source.fail = True
    for lo, hi in ((START, gap - DAY), (gap + DAY, END)):
        part = replace(query, start=lo, end=hi)
        assert data.daily_bars(part).require_all()[CODE].rows == tuple(
            row for row in first[CODE].rows if lo <= row.trade_date <= hi)
    assert not bar_calls(source)
    assert data.daily_bars(query).items[0].status == 'error'
    source.fail = False
    source.calls.clear()
    assert data.daily_bars(query).require_all() == first
    assert bar_calls(source) == [(gap, gap)]
    source.rows = tuple(sorted(source.rows + (bar(gap, 12.),), key=lambda row: row.trade_date))
    source.calls.clear()
    fixed = data.daily_bars(query).require_all()[CODE].rows
    assert fixed[2].close == 12. and fixed[2].source_suspension_flag == 0
    assert bar_calls(source) == [(gap, gap)]
    source.fail = True
    assert data.daily_bars(query).require_all()[CODE].rows == fixed


def test_refresh_retracts_old_coverage_for_a_new_internal_gap(market):
    source, data, _ = market
    data.daily_bars(WEEK).require_all()
    gap = START + 2 * DAY
    source.rows = tuple(row for row in source.rows if row.trade_date != gap)
    result = data.daily_bars(replace(WEEK, refresh=True)).require_all()[CODE]
    assert result.rows[2].source_suspension_flag == 1
    assert gaps(START, END, data.read(PARTITION, START, END, 'daily_bars').coverage) == ((gap, gap),)
    source.fail = True
    assert data.daily_bars(WEEK).items[0].status == 'error'
    assert data.daily_bars(replace(WEEK, end=gap - DAY)).require_all()[CODE].rows == source.rows[:2]


@pytest.mark.parametrize('lost', [START, START + DAY])
def test_new_partial_sample_does_not_erase_a_previously_proven_day(market, lost):
    source, data, _ = market
    original = source.rows
    data.daily_bars(WEEK).require_all()
    # A revised calendar drops a real day. The new sample also lacks a
    # different session, so it cannot supersede existing proven history.
    source.get_trading_dates = lambda req: tuple(row.trade_date for row in original
                                                if req.start <= row.trade_date <= req.end and row.trade_date != lost)
    data.trading_dates(TradingDatesRequest('SH', START, END, refresh=True))
    source.rows = tuple(row for row in original if row.trade_date not in (lost, END - DAY))
    data.daily_bars(WEEK).require_all()
    snapshot = data.read(PARTITION, START, END, 'daily_bars')
    assert snapshot.rows == original[:-1]
    source.rows = original
    assert data.daily_bars(DailyBarsQuery((CODE,), lost, lost, fill_data=False)).require_all()[CODE].rows == (bar(lost),)


def test_corrected_calendar_rechecks_stored_segments_even_if_database_write_fails(market, monkeypatch):
    source, data, now = market
    data.policies = dict(data.policies, trading_dates=Freshness('ttl', 60))
    original = source.rows
    missed, suspended = START + DAY, END - DAY
    calendar = source.get_trading_dates
    source.get_trading_dates = lambda query: tuple(d for d in calendar(query) if d != missed)
    source.rows = tuple(r for r in original if r.trade_date not in (missed, suspended))
    query = replace(WEEK, fill_data=False)
    data.daily_bars(query).require_all()
    source.get_trading_dates = calendar
    source.rows = tuple(r for r in original if r.trade_date != suspended)
    now[0] += timedelta(seconds=60)
    monkeypatch.setattr(data.repository, 'write', lambda writes: False)
    expected = tuple(r for r in source.rows if r.trade_date <= END)
    assert data.daily_bars(query).require_all()[CODE].rows == expected


def test_each_fully_recovered_gap_is_reused_while_another_remains_unknown(market):
    source, data, _ = market
    original = source.rows
    missing = (START + DAY, END - DAY)
    source.rows = tuple(r for r in original if r.trade_date not in missing)
    data.daily_bars(WEEK).require_all()
    source.rows = tuple(r for r in original if r.trade_date != missing[-1])
    result = data.daily_bars(WEEK).require_all()[CODE].rows
    assert result[1].volume > 0 and result[-2].source_suspension_flag == 1
    source.calls.clear()
    assert data.daily_bars(WEEK).require_all()[CODE].rows == result
    assert bar_calls(source) == [(missing[-1], missing[-1])]


@pytest.mark.parametrize('edge', [START, END])
def test_partial_runs_do_not_hide_a_later_recovered_boundary(market, edge):
    source, data, _ = market
    original = source.rows
    calendar = source.get_trading_dates
    source.get_trading_dates = lambda req: tuple(day for day in calendar(req) if day != edge)
    source.rows = tuple(row for row in original if row.trade_date not in (edge, START + 2 * DAY))
    query = replace(WEEK, fill_data=False)
    data.daily_bars(query).require_all()

    source.rows = original
    source.get_trading_dates = calendar
    request = replace(query, start=edge, end=edge) if edge == START else replace(query, start=None, count=1)
    assert data.daily_bars(request).require_all()[CODE].rows == (bar(edge),)
    assert data.daily_bars(query).require_all()[CODE].rows == original[:-1]


def test_verified_holiday_prefix_does_not_force_a_full_read_for_an_internal_gap(market):
    source, data, _ = market
    # The requested window starts on the weekend, with a missing session
    # between two actual prices later in the window.
    earlier = START - 3 * DAY
    listed = replace(instrument(), listed_date=KnownDate(earlier))
    source.get_details = lambda q: BatchResult((Success(CODE, listed),))
    dates = (earlier,) + tuple(row.trade_date for row in source.rows)
    gap = START + 2 * DAY
    source.rows = tuple(bar(day) for day in dates if day != gap)
    source.get_trading_dates = lambda q: tuple(day for day in dates if q.start <= day <= q.end)
    request = replace(WEEK, start=earlier + DAY)
    expected = data.daily_bars(request).require_all()
    source.calls.clear()
    assert data.daily_bars(request).require_all() == expected
    assert bar_calls(source) == [(gap, gap)]


def test_daily_stats_count_a_cached_stretch_between_two_holes_only_once(market):
    from qmt_rpyc.storage.stats import CacheStats

    source, data, _ = market
    data.stats = CacheStats()
    source.rows = tuple(r for r in source.rows if r.trade_date not in (START + DAY, END - DAY))
    first = data.daily_bars(WEEK).require_all()
    assert data.daily_bars(WEEK).require_all() == first
    data.daily_bars(replace(WEEK, start=START, end=START)).require_all()
    data.daily_bars(replace(WEEK, refresh=True)).require_all()
    counts = data.stats.snapshot(data.repository)['datasets']['daily_bars']
    assert (counts['hits'], counts['partial_hits'], counts['misses']) == (1, 1, 2)
    assert counts['source_reasons'] == {'missing': 1, 'coverage': 1, 'refresh': 1}
    assert counts['source_calls'] == 3 and counts['source_time_ms'] > 0
    assert counts['duplicate_rows'] == 1


def test_daily_stats_record_source_errors_and_do_not_count_expired_prices_as_duplicates(market):
    from qmt_rpyc.storage.stats import CacheStats

    source, data, now = market
    data.stats = CacheStats()
    data.policies = dict(data.policies, daily_bars=Freshness('ttl', 30))
    data.daily_bars(WEEK).require_all()
    now[0] += timedelta(seconds=30)
    source.fail = True
    assert data.daily_bars(WEEK).items[0].status == 'error'
    source.fail = False
    data.daily_bars(WEEK).require_all()
    counts = data.stats.snapshot(data.repository)['datasets']['daily_bars']
    assert counts['misses'] == 3 and counts['duplicate_rows'] == 0
    assert counts['source_reasons'] == {'missing': 1, 'expired': 2}


def test_left_weekend_extension_requires_a_proven_prior_session(market):
    source, data, _ = market
    data.trading_dates(TradingDatesRequest('SH', START, MONDAY))
    base = replace(WEEK, start=MONDAY, end=MONDAY)
    expected = data.daily_bars(base).require_all()
    source.calls.clear()
    extended = replace(base, start=END + DAY)
    assert data.daily_bars(extended).require_all() == expected
    assert bar_calls(source) == [(END + DAY, MONDAY - DAY)]
    source.fail = True
    assert data.daily_bars(extended).require_all() == expected


@pytest.mark.parametrize('seed', ['suffix', 'unfilled', 'cold'])
def test_calendar_start_is_not_evidence_for_empty_prefix(market, seed):
    source, data, _ = market
    source.rows = (bar(MONDAY),)
    source.get_trading_dates = lambda query: (MONDAY,) if (not query.start or query.start <= MONDAY) and MONDAY <= query.end else ()
    base = replace(WEEK, start=MONDAY, end=MONDAY)
    if seed == 'suffix':
        data.daily_bars(base).require_all()
    elif seed == 'unfilled':
        data.daily_bars(replace(base, start=END, fill_data=False)).require_all()
    original = source.get_daily_bars
    halted = replace(bar(END), volume=0, turnover=0., source_suspension_flag=1)

    def read(query):
        if query.fill_data and query.start == END:
            return BatchResult((Success(CODE, DailyBarSeries((halted,) + source.rows, 'none')),))
        return original(query)

    source.get_daily_bars = read
    assert data.daily_bars(replace(base, start=END)).require_all()[CODE].rows == (halted, bar(MONDAY))


def test_stats_count_an_anchor_even_if_count_trims_it(market):
    from qmt_rpyc.storage.stats import CacheStats

    source, data, _ = market
    source.rows = (bar(MONDAY, 12.),)
    source.get_trading_dates = lambda q: tuple(day for day in (MONDAY, MONDAY + DAY)
                                                if q.start <= day <= q.end)
    data.daily_bars(DailyBarsQuery((CODE,), MONDAY, MONDAY)).require_all()
    data.stats = CacheStats()
    last = data.daily_bars(DailyBarsQuery((CODE,), count=1)).require_all()[CODE].rows
    assert last[0].close == 12. and last[0].source_suspension_flag == 1
    assert data.stats.snapshot(data.repository)['datasets']['daily_bars']['partial_hits'] == 1


def test_stats_whole_fallback_never_counts_a_replaced_day_as_reused(market):
    from qmt_rpyc.storage.stats import CacheStats

    source, data, _ = market
    initial = source.rows
    calendar = source.get_trading_dates
    gap = START + 2 * DAY
    source.get_trading_dates = lambda q: tuple(d for d in calendar(q) if d != gap)
    source.rows = tuple(r for r in initial if r.trade_date != gap)
    data.daily_bars(WEEK).require_all()
    source.get_trading_dates = calendar
    data.trading_dates(TradingDatesRequest('SH', START, END, refresh=True))
    source.rows = tuple(bar(r.trade_date, 15.) for r in initial if r.trade_date != START + DAY)
    data.stats = CacheStats()
    rows = data.daily_bars(WEEK).require_all()[CODE].rows
    assert rows[1].close == 15. and rows[1].source_suspension_flag == 1
    assert data.stats.snapshot(data.repository)['datasets']['daily_bars']['misses'] == 1


def test_verified_weekend_prefix_survives_restart_offline(market):
    source, data, now = market
    query = replace(WEEK, start=END + DAY, end=MONDAY)
    expected = data.daily_bars(query).require_all()
    source.fail = True
    restarted = PersistentData(source.providers(), data.repository, data.policies, clock=lambda: now[0],
                               evidence=data.evidence)
    assert restarted.daily_bars(query).require_all() == expected


def test_refresh_rejects_an_obsolete_calendar_origin(market):
    source, data, _ = market
    source.rows = (bar(START), bar(START + 2 * DAY))
    source.get_trading_dates = lambda q: tuple(r.trade_date for r in source.rows
                                                if (not q.start or q.start <= r.trade_date) and r.trade_date <= q.end)
    data.daily_bars(replace(WEEK, start=START + DAY, end=START + 2 * DAY)).require_all()
    source.rows = (bar(MONDAY),)
    source.get_trading_dates = lambda q: (MONDAY,) if (not q.start or q.start <= MONDAY) and MONDAY <= q.end else ()
    held = replace(bar(END), volume=0, turnover=0., source_suspension_flag=1)
    original = source.get_daily_bars

    def read(q):
        if q.fill_data and q.start == END:
            return BatchResult((Success(CODE, DailyBarSeries((held, bar(MONDAY)), 'none')),))
        return original(q)

    source.get_daily_bars = read
    query = replace(WEEK, end=MONDAY, start=END)
    assert data.daily_bars(replace(query, refresh=True)).require_all()[CODE].rows == (held, bar(MONDAY))
    assert data.daily_bars(query).require_all()[CODE].rows == (held, bar(MONDAY))


def test_one_proven_preceding_session_suffices_for_an_offline_weekend(market):
    source, data, _ = market
    data.daily_bars(replace(WEEK, start=END, end=MONDAY)).require_all()
    source.fail = True
    request = replace(WEEK, start=END + DAY, end=MONDAY)
    assert data.daily_bars(request).require_all()[CODE].rows == (bar(MONDAY),)
