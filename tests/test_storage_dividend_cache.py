"""BigQMT exposes one validated event collection per security, even for bounded reads."""
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage
from qmt_rpyc.contracts.market import DailyBarsQuery
from qmt_rpyc.contracts.reference import DividendQuery
from qmt_rpyc.market_time import market_day
from qmt_rpyc.storage.adjustment import midnight
from qmt_rpyc.storage.policy import Freshness, StorageConfig
from qmt_rpyc.storage.repository import Partition, Repository, Write
from qmt_rpyc.storage.service import PersistentData

from tests.fixtures import service
from tests.storage_test_helpers import NOW, setup

CODE = '600000.SH'
FIRST, LAST = date(2026, 9, 17), date(2026, 9, 18)
DAY = timedelta(days=1)
TODAY = market_day(NOW)
FULL = DividendQuery(CODE)
HISTORY = DividendQuery(CODE, LAST, LAST)
CURRENT = DividendQuery(CODE, LAST, TODAY)
BARS = DailyBarsQuery((CODE,), FIRST, LAST, adjustment='front_ratio', event_cutoff=LAST)


def stamp(day):
    return int(midnight(day).timestamp() * 1000)


@pytest.fixture
def market(service, tmp_path):
    source = service._dispatcher.providers
    now = [NOW]
    source.market.market_date = lambda: market_day(now[0])
    factors = {
        stamp(TODAY + DAY): [1, 0, 0, 0, 0, 0, 1.3],
        stamp(LAST) + 1000: [1, 0, 0, 0, 0, 0, 1.2],
        stamp(LAST): [1, 0, 0, 0, 0, 0, 1.1],
        stamp(FIRST - DAY): [1, 0, 0, 0, 0, 0, 1.4],
    }
    calls = []

    def read(code):
        calls.append(code)
        return factors

    service._synthetic_context.get_divid_factors = read
    config = StorageConfig.from_config({}, tmp_path)
    repo = Repository(config.path, config.source_scope)
    try:
        data = PersistentData(source, repo, config.policies, clock=lambda: now[0],
                              evidence=BigQmtCoverage(source.market, clock=lambda: now[0]))
        yield SimpleNamespace(data=data, now=now, factors=factors, calls=calls)
    finally:
        repo.close()


@pytest.mark.parametrize('first_query', [HISTORY, CURRENT, DividendQuery(CODE, TODAY), FULL])
def test_replay_filters_one_complete_collection_without_losing_same_day_events(market, first_query):
    data = market.data
    queries = (first_query, HISTORY, CURRENT, DividendQuery(CODE, end=LAST), DividendQuery(CODE, TODAY), FULL)
    expected = tuple(data.source.reference.get_dividend_events(query) for query in queries)
    market.calls.clear()
    assert data.dividends(first_query) == expected[0]
    bars = data.daily_bars(BARS).require_all()[CODE]
    assert [row.close for row in bars.rows] == [10.2 / 1.1 / 1.2, 10.2]
    assert tuple(data.dividends(query) for query in queries) == expected
    assert data.daily_bars(BARS).require_all()[CODE] == bars
    assert market.calls == [CODE]


def test_partial_refresh_replaces_complete_snapshot_including_empty_and_changed_events(market):
    data = market.data
    data.dividends(FULL)
    market.factors[stamp(TODAY)] = [1, 0, 0, 0, 0, 0, 2]
    today_only = DividendQuery(CODE, TODAY, TODAY, refresh=True)
    today = data.dividends(today_only)
    assert len(today) == 1 and today[0].dr == 2
    assert today[0] in data.dividends(FULL)
    bars = data.daily_bars(replace(BARS, event_cutoff=TODAY)).require_all()[CODE]
    assert bars.rows[-1].close == 10.2 / 2
    market.factors.clear()
    assert data.dividends(replace(HISTORY, refresh=True)) == ()
    assert data.dividends(CURRENT) == data.dividends(FULL) == ()
    assert data.daily_bars(BARS).require_all()[CODE].rows[0].close == 10.2
    assert market.calls == [CODE] * 3


def test_failed_refresh_of_bounded_window_preserves_previous_complete_snapshot(market):
    data = market.data
    previous = data.dividends(FULL)
    market.factors.pop(stamp(LAST))
    market.factors[stamp(TODAY + DAY)] = [1]  # Invalid even though outside the requested dates.
    with pytest.raises(ValueError):
        data.dividends(replace(HISTORY, refresh=True))
    assert data.dividends(FULL) == previous
    assert len(data.dividends(HISTORY)) == 2
    assert market.calls == [CODE, CODE]


def test_complete_collection_expires_but_historical_coverage_remains_available(market):
    data = market.data
    historical = data.dividends(HISTORY)
    market.now[0] = NOW.replace(hour=16)  # Shanghai midnight, same UTC day.
    market.factors[stamp(TODAY)] = [1, 0, 0, 0, 0, 0, 2]
    assert data.dividends(HISTORY) == historical
    assert market.calls == [CODE]
    assert data.dividends(DividendQuery(CODE, TODAY, TODAY))[0].dr == 2
    assert data.dividends(FULL)[-2].dr == 2
    assert market.calls == [CODE, CODE]


@pytest.mark.parametrize('category', ['dividend_events', 'adjustment_events'])
def test_bounded_current_reads_observe_both_ttls_without_extending_them(market, category):
    data = market.data
    data.policies = dict(data.policies, **{category: Freshness('ttl', 60)})
    before = data.dividends(CURRENT)
    market.factors.clear()
    market.now[0] += timedelta(seconds=30)
    assert data.dividends(CURRENT) == before
    market.now[0] += timedelta(seconds=30)
    assert data.dividends(CURRENT) == ()
    assert market.calls == [CODE, CODE]


def test_legacy_history_alone_does_not_attest_the_complete_collection(market):
    data = market.data
    rows = data.source.reference.get_dividend_events(HISTORY)
    data.repository.write((Write(Partition('dividend_events', CODE), rows, LAST, LAST, True, NOW),))
    market.calls.clear()
    assert data.dividends(HISTORY) == rows
    assert not market.calls
    assert len(data.dividends(FULL)) == 4
    assert market.calls == [CODE]


def test_other_providers_keep_the_original_bounded_query(setup):
    source, _, data, _ = setup
    assert data.dividends(HISTORY) == ()
    assert data.dividends(FULL) == ()
    assert source.calls == [('events', HISTORY), ('events', FULL)]
