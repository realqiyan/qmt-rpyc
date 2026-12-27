"""Counted history uses only the fresh, continuously proven suffix."""
from dataclasses import replace
from datetime import timedelta

import pytest

from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage
from qmt_rpyc.contracts.market import DailyBarsQuery, TradingDatesRequest
from qmt_rpyc.market_time import market_day
from qmt_rpyc.storage.policy import Freshness
from qmt_rpyc.storage.repository import Partition, Write

from tests.storage_test_helpers import END, START, bar, setup

CODE = '600000.SH'
DAY = timedelta(days=1)


@pytest.fixture
def market(setup):
    source, repo, data, now = setup
    data.evidence = BigQmtCoverage(source, clock=lambda: now[0])
    data.daily_bars(DailyBarsQuery((CODE,), START, END)).require_all()
    source.calls.clear()
    return source, repo, data, now


@pytest.mark.parametrize('calendar', [False, True])
def test_closed_count_fetches_only_the_requested_rows_offline(market, calendar, monkeypatch):
    source, repo, data, _ = market
    source.fail = True
    fetched = []

    def track(cursor, row):
        if cursor.description[0][0] == ('value' if calendar else 'trade_date'):
            fetched.append(row)
        return row

    # Measure SQLite rows consumed by a single-security query, independently
    # of how the rows are ordered or decoded.
    with repo.connection() as db:
        monkeypatch.setattr(db, 'row_factory', track)
    end = END - DAY
    expected = source.rows[-3:-1]
    if calendar:
        dates = data.trading_dates(TradingDatesRequest('SH', end=end, count=2))
        assert dates == tuple(row.trade_date for row in expected)
    else:
        query = DailyBarsQuery((CODE,), end=end, count=2)
        assert data.daily_bars(query).require_all()[CODE].rows == expected
    assert source.calls == []
    assert len(fetched) == 2


def test_expired_middle_fragment_breaks_both_counted_suffixes(market):
    source, _, data, now = market
    now[0] += timedelta(seconds=59)
    data.policies = dict(data.policies, daily_bars=Freshness('ttl', 60), trading_dates=Freshness('ttl', 60))
    for start, end in ((START, START + DAY), (END - DAY, END)):
        data.daily_bars(DailyBarsQuery((CODE,), start, end, refresh=True)).require_all()
    source.fail = True
    source.calls.clear()
    bars = DailyBarsQuery((CODE,), end=END, count=2)
    dates = TradingDatesRequest('SH', end=END, count=2)
    assert data.daily_bars(replace(bars, count=5)).require_all()[CODE].rows == source.rows
    assert data.trading_dates(replace(dates, count=5)) == tuple(row.trade_date for row in source.rows)
    now[0] += timedelta(seconds=1)
    assert data.daily_bars(bars).require_all()[CODE].rows == source.rows[-2:]
    assert data.trading_dates(dates) == (END - DAY, END)
    assert source.calls == []
    assert data.daily_bars(replace(bars, count=3)).items[0].status == 'error'
    with pytest.raises(ProviderError):
        data.trading_dates(replace(dates, count=3))
    assert source.calls == [('bars', replace(bars, count=3, fill_data=False)),
                            ('calendar', replace(dates, count=3))]


@pytest.mark.parametrize('query', [
    TradingDatesRequest('SH', end=END),
    TradingDatesRequest('SH', end=END, count=6),
    TradingDatesRequest('SH', end=END, count=1, refresh=True),
    TradingDatesRequest('SH', end=END + DAY, count=1),
])
def test_unproven_or_forced_calendar_preserves_original_request(market, query):
    source, _, data, _ = market
    source.fail = True
    with pytest.raises(ProviderError):
        data.trading_dates(query)
    assert source.calls == [('calendar', query)]


def test_live_count_limits_history_before_the_unproven_tail(market):
    source, repo, data, now = market
    today = market_day(now[0])
    yesterday = today - DAY
    # A previous incomplete response left an observation after verified history.
    assert repo.write((Write(Partition('daily_bars', CODE), (bar(yesterday, 999.),),
                             yesterday, yesterday, False, now[0], preserve_coverage=True),))
    source.rows += (bar(yesterday, 12.), bar(today, 13.))
    query = DailyBarsQuery((CODE,), count=4, fill_data=False)
    assert data.daily_bars(query).require_all()[CODE].rows == source.rows[-4:]
    assert [req for name, req in source.calls if name == 'bars'] == [
        replace(query, start=END + DAY, end=today, count=None)]
