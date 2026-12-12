"""Persistent storage daily bar coverage, unfinished boundaries, count, and calendars."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import sqlite3
import threading
import time

import pytest

from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.adapters.interfaces import Providers
from qmt_rpyc.adapters.storage_evidence import ConservativeEvidence, QmtCoverage
from qmt_rpyc.contracts.common import BatchResult, CachedCodesRequest, Failure, ItemError, RefreshRequest, Success
from qmt_rpyc.contracts.financials import BalanceRecord, FinancialQuery, FinancialReports
from qmt_rpyc.contracts.instruments import DatePlaceholder, Instrument, KnownDate
from qmt_rpyc.contracts.market import DailyBar, DailyBarSeries, DailyBarsQuery, TradingDatesRequest
from qmt_rpyc.contracts.operations import OPERATIONS
from qmt_rpyc.contracts.options import ExpiryDates, ExpiryDatesRequest, OptionContract
from qmt_rpyc.contracts.reference import DividendEvent, DividendQuery
from qmt_rpyc.contracts.system import Capabilities, Capability
from qmt_rpyc.storage.adjustment import AdjustmentPolicy, midnight
from qmt_rpyc.storage.coverage import gaps
from qmt_rpyc.market_time import SHANGHAI
from qmt_rpyc.storage.policy import Freshness, StorageConfig
from qmt_rpyc.storage.providers import decorate
from qmt_rpyc.storage.repository import Partition, Repository, Write
from qmt_rpyc.storage.service import PersistentData

from tests.storage_test_helpers import (
    AllModes,
    END,
    NOW,
    Observed,
    Proven,
    START,
    Source,
    bar,
    instrument,
    setup,
)


def test_range_reuse_partial_hit_and_source_namespace(setup):
    source,repo,data,_=setup
    first=DailyBarsQuery(('600000.SH',),START,START+timedelta(days=1),fill_data=False)
    assert len(data.daily_bars(first).require_all()['600000.SH'].rows)==2
    source.calls.clear()
    query=replace(first,end=END)
    result=data.daily_bars(query).require_all()['600000.SH']
    assert len(result.rows)==5
    assert [(r.start,r.end) for name,r in source.calls if name=='bars']==[(START+timedelta(days=2),END)]
    source.fail=True
    assert len(data.daily_bars(query).require_all()['600000.SH'].rows)==5
    other=Repository(repo.path,'other-source')
    assert other.read(Partition('daily_bars','600000.SH'),START,END,Freshness('forever'),NOW).coverage==()


def test_unproved_source_result_returns_but_never_claims_coverage(setup):
    source,repo,data,_=setup
    data.evidence=ConservativeEvidence()
    request=DailyBarsQuery(('600000.SH',),START,END,fill_data=False)
    assert len(data.daily_bars(request).require_all()['600000.SH'].rows)==5
    snapshot=repo.read(Partition('daily_bars','600000.SH'),START,END,Freshness('forever'),NOW)
    assert snapshot.coverage==()
    assert len(snapshot.rows)==5
    source.fail=True
    assert data.daily_bars(request).items[0].status=='error'


def test_today_bars_are_never_persisted(setup):
    source,repo,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today),)
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=False)
    assert len(data.daily_bars(request).require_all()['600000.SH'].rows)==6
    rows=repo.read(Partition('daily_bars','600000.SH'),START,today,Freshness('forever'),NOW).rows
    assert all(row.trade_date<today for row in rows)


@pytest.mark.parametrize('refresh', [False, True])
def test_midnight_during_daily_acquisition_does_not_promote_open_rows(setup, refresh):
    source,repo,data,now=setup
    today=now[0].astimezone(SHANGHAI).date()
    source.rows+=(bar(today,123.),)
    original=source.get_daily_bars
    def crosses_midnight(request):
        result=original(request)
        now[0]+=timedelta(days=1)
        return result
    source.get_daily_bars=crosses_midnight
    result=data.daily_bars(DailyBarsQuery(('600000.SH',),START,today,fill_data=False,refresh=refresh)).require_all()
    assert result['600000.SH'].rows[-1].close==123.
    stored=repo.read(Partition('daily_bars','600000.SH'),START,today,Freshness('forever'),now[0])
    assert all(row.trade_date<today for row in stored.rows)
    assert all(hi<today for _,hi in stored.coverage)
    with sqlite3.connect(repo.path) as db:
        assert db.execute("SELECT count(*) FROM cache_coverage WHERE dataset IN ('daily_bars','trading_dates') AND end_day>=?",
                          (today.toordinal(),)).fetchone()[0]==0


@pytest.mark.parametrize('refresh', [False, True])
@pytest.mark.parametrize('start', [START, NOW.astimezone(SHANGHAI).date()])
def test_cold_and_refreshed_calendar_never_persist_the_acquisition_day(setup, refresh, start):
    source,repo,data,now=setup
    today=now[0].astimezone(SHANGHAI).date()
    source.rows+=(bar(today),)
    original=source.get_trading_dates
    def crosses_midnight(request):
        result=original(request)
        now[0]+=timedelta(days=1)
        return result
    source.get_trading_dates=crosses_midnight
    days=data.trading_dates(TradingDatesRequest('SH',start,today,refresh=refresh))
    assert days[-1]==today
    with sqlite3.connect(repo.path) as db:
        assert db.execute('SELECT count(*) FROM trading_dates WHERE day>=?',(today.toordinal(),)).fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM cache_coverage WHERE end_day>=?',(today.toordinal(),)).fetchone()[0]==0


def test_closed_windows_never_resolve_the_unfinished_boundary(setup):
    source,_,data,_=setup
    source.calls.clear()
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    # Resolving the beginning costs one instrument read; no calendar is involved.
    assert [name for name,_ in source.calls]==['details','bars']


def test_open_window_splits_closed_history_from_the_unfinished_tail(setup):
    source,repo,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.rows+=(bar(today,close=11.),)
    source.calls.clear()
    result=data.daily_bars(DailyBarsQuery(('600000.SH',),START,today,fill_data=False)).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        tuple(START+timedelta(days=i) for i in range(5))+(today,))
    assert [(r.start,r.end) for name,r in source.calls if name=='bars']==[(END+timedelta(days=1),today)]
    snapshot=repo.read(Partition('daily_bars','600000.SH'),START,today,Freshness('forever'),NOW)
    assert snapshot.coverage==((START,END),)
    assert max(row.trade_date for row in snapshot.rows)==END


def test_count_query_splices_the_confirmed_suffix_with_the_unfinished_tail(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.rows+=(bar(today,close=11.),)
    source.calls.clear()
    request=DailyBarsQuery(('600000.SH',),end=today,count=2,fill_data=False)
    result=data.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(END,today)
    assert [(r.start,r.end) for name,r in source.calls if name=='bars']==[(END+timedelta(days=1),today)]


def test_count_through_today_never_returns_more_than_requested(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    # Two closed days beyond the proven boundary: the whole remainder is read,
    # but a counted request must still answer at most count rows.
    source.rows+=(bar(END+timedelta(days=1)),bar(END+timedelta(days=2)))
    source.calls.clear()
    request=DailyBarsQuery(('600000.SH',),end=today,count=1,fill_data=False)
    result=data.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(END+timedelta(days=2),)


def test_only_real_bars_are_stored_when_coverage_cannot_be_proven(setup):
    source,repo,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    # Without coverage evidence the rows are observed only, and still the real ones:
    # the filled series is rebuilt at derivation time, never stored.
    data.evidence=Observed()
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=True)
    assert len(data.daily_bars(request).require_all()['600000.SH'].rows)==6
    snapshot=repo.read(Partition('daily_bars','600000.SH'),date.min,date.max,Freshness('forever'),NOW)
    assert snapshot.coverage==()
    assert tuple(row.trade_date for row in snapshot.rows)==tuple(START+timedelta(days=i) for i in range(5))


def test_the_boundary_follows_the_stored_coverage_across_days(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=False)
    assert len(data.daily_bars(request).require_all()['600000.SH'].rows)==6
    # A cold cache is seeded by the exact original request, up to the last closed day.
    assert [r for name,r in source.calls if name=='bars']==[request]
    assert repo.read(Partition('daily_bars','600000.SH'),START,today,Freshness('forever'),NOW).coverage==(
        (START,today-timedelta(days=1)),)
    tomorrow=today+timedelta(days=1)
    now[0]+=timedelta(days=1)
    source.rows+=(bar(tomorrow,close=12.),)
    source.calls.clear()
    result=data.daily_bars(replace(request,end=tomorrow)).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        tuple(START+timedelta(days=i) for i in range(5))+(today,tomorrow))
    # Only what the cache does not prove is read again, and only its closed part is stored.
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,start=today,end=tomorrow,count=None,adjustment='none',fill_data=False)]
    snapshot=repo.read(Partition('daily_bars','600000.SH'),date.min,date.max,Freshness('forever'),now[0])
    assert snapshot.coverage==((START,today-timedelta(days=1)),(today,today))
    assert max(row.trade_date for row in snapshot.rows)==today


def test_the_unproven_remainder_proves_and_stores_only_its_closed_part(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    closed=date(2026,9,28)
    source.rows+=(bar(closed),bar(today,close=11.))
    real=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                        evidence=QmtCoverage(source,clock=lambda:now[0]),adjustment=AdjustmentPolicy())
    real.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.calls.clear()
    result=real.daily_bars(DailyBarsQuery(('600000.SH',),START,today,fill_data=False)).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        tuple(START+timedelta(days=i) for i in range(5))+(closed,today))
    # One bars read for the remainder, one calendar read proving its closed part.
    assert [(name,r.start,r.end) for name,r in source.calls]==[
        ('bars',END+timedelta(days=1),today),('calendar',END+timedelta(days=1),closed)]
    snapshot=repo.read(Partition('daily_bars','600000.SH'),START,today,Freshness('forever'),NOW)
    assert snapshot.coverage==((START,END),(END+timedelta(days=1),closed))
    assert max(row.trade_date for row in snapshot.rows)==closed
    source.calls.clear()
    real.daily_bars(DailyBarsQuery(('600000.SH',),START,today,fill_data=False)).require_all()
    # The stored calendar now proves the boundary, so only the live day is read.
    assert [name for name,_ in source.calls]==['bars']


def test_an_unusable_calendar_keeps_the_answer_without_new_coverage(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    closed=date(2026,9,28)
    source.rows+=(bar(closed),bar(today,close=11.))
    real=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                        evidence=QmtCoverage(source,clock=lambda:now[0]),adjustment=AdjustmentPolicy())
    real.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    def broken(request):
        raise RuntimeError('calendar exploded')
    source.get_trading_dates=broken
    source.calls.clear()
    result=real.daily_bars(DailyBarsQuery(('600000.SH',),START,today,fill_data=False)).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        tuple(START+timedelta(days=i) for i in range(5))+(closed,today))
    assert [name for name,_ in source.calls]==['bars']
    snapshot=repo.read(Partition('daily_bars','600000.SH'),START,today,Freshness('forever'),NOW)
    assert snapshot.coverage==((START,END),)
    assert max(row.trade_date for row in snapshot.rows)==END


def test_unfinished_tail_failure_fails_the_item_without_history_or_writes(setup):
    source,repo,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.rows+=(bar(today,close=11.),)
    source.calls.clear()
    original=source.get_daily_bars
    def refuse_tail(request):
        if request.start is not None and request.start>END:
            source.calls.append(('bars',request))
            raise ProviderError('NOT_CONNECTED','market.get_daily_bars','offline')
        return original(request)
    source.get_daily_bars=refuse_tail
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=False)
    result=data.daily_bars(request)
    assert result.items[0].error.error_type=='SOURCE_ERROR'
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,start=END+timedelta(days=1),count=None,adjustment='none',fill_data=False)]
    snapshot=repo.read(Partition('daily_bars','600000.SH'),START,today,Freshness('forever'),NOW)
    assert snapshot.coverage==((START,END),)
    assert max(row.trade_date for row in snapshot.rows)==END


def test_unprovable_closed_window_keeps_the_exact_original_request(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    strict=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                          evidence=Observed(),adjustment=AdjustmentPolicy())
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=False)
    result=strict.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        tuple(START+timedelta(days=i) for i in range(5))+(today,))
    assert source.calls[-1]==('bars',request)
    assert repo.read(Partition('daily_bars','600000.SH'),START,today,Freshness('forever'),NOW).coverage==()


def test_refresh_at_the_unfinished_boundary_keeps_the_exact_original_request(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.rows+=(bar(today,close=11.),)
    source.calls.clear()
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=False,refresh=True)
    result=data.daily_bars(request).require_all()
    assert len(result['600000.SH'].rows)==6
    assert [r for name,r in source.calls if name=='bars']==[request]


def test_refresh_at_the_unfinished_boundary_resolves_no_calendar(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.rows+=(bar(today,close=11.),)
    source.calls.clear()
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=False,refresh=True)
    data.daily_bars(request).require_all()
    assert [name for name,_ in source.calls]==['bars']


def test_an_unset_beginning_is_resolved_to_a_bounded_reusable_window(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    request=DailyBarsQuery(('600000.SH',),end=today,fill_data=False)
    source.calls.clear()
    result=data.daily_bars(request).require_all()
    assert len(result['600000.SH'].rows)==6
    # The open beginning starts at the listing date here, and that resolved window is
    # what the source is asked for and what becomes reusable.
    assert [r for name,r in source.calls if name=='bars']==[replace(request,start=START,end=today)]
    assert repo.read(Partition('daily_bars','600000.SH'),date.min,date.max,
                     Freshness('forever'),now[0]).coverage==((START,today-timedelta(days=1)),)


def test_a_beginning_before_the_listing_date_starts_at_the_listing_date(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    request=DailyBarsQuery(('600000.SH',),START-timedelta(days=40),today,fill_data=True)
    source.calls.clear()
    result=data.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)[0]==START
    # The source fabricates a row for every session before the listing, so the window
    # starts there instead of asking for those days.
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,start=START,end=today,adjustment='none',fill_data=False)]


def test_an_unknown_listing_date_leaves_the_requested_beginning_alone(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    source.get_details=lambda request: BatchResult(tuple(
        Success(code,replace(instrument(),listed_date=DatePlaceholder('0'))) for code in request.codes))
    early=START-timedelta(days=40)
    request=DailyBarsQuery(('600000.SH',),early,today,fill_data=False)
    source.calls.clear()
    data.daily_bars(request).require_all()
    assert [r for name,r in source.calls if name=='bars']==[replace(request,start=early,end=today)]


def test_an_unset_beginning_without_a_listing_date_is_a_one_year_window(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    source.get_details=lambda request: BatchResult(tuple(
        Success(code,replace(instrument(),listed_date=KnownDate(date(2000,1,1)))) for code in request.codes))
    request=DailyBarsQuery(('600000.SH',),end=today,fill_data=False)
    source.calls.clear()
    data.daily_bars(request).require_all()
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,start=today-timedelta(days=365),end=today)]


@pytest.mark.parametrize('window',[lambda today:(START,today+timedelta(days=1)),lambda today:(today,today)])
def test_windows_without_a_closed_part_keep_the_exact_original_request(setup,window):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.rows+=(bar(today,close=11.),)
    source.calls.clear()
    request=DailyBarsQuery(('600000.SH',),*window(today),fill_data=False)
    data.daily_bars(request).require_all()
    assert [r for name,r in source.calls if name=='bars']==[request]


def test_calendar_splits_closed_days_from_the_unfinished_tail(setup):
    source,repo,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today),)
    data.trading_dates(TradingDatesRequest('SH',START,END))
    source.calls.clear()
    days=data.trading_dates(TradingDatesRequest('SH',START,today))
    assert days==tuple(START+timedelta(days=i) for i in range(5))+(today,)
    assert [(r.start,r.end) for name,r in source.calls if name=='calendar']==[(END+timedelta(days=1),today)]
    stored=repo.read(Partition('trading_dates','SH'),START,today,Freshness('forever'),NOW)
    assert max(stored.rows)==END


def test_a_cold_calendar_request_is_answered_by_the_original_source_query(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today),)
    real=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                        evidence=QmtCoverage(source,clock=lambda:now[0]),adjustment=AdjustmentPolicy())
    days=real.trading_dates(TradingDatesRequest('SH',START,today))
    assert days==tuple(START+timedelta(days=i) for i in range(5))+(today,)
    assert [(r.start,r.end) for name,r in source.calls if name=='calendar']==[(START,today)]
    # The unfinished day is answered but neither its row nor metadata is stored.
    stored=repo.read(Partition('trading_dates','SH'),START,today,Freshness('forever'),NOW)
    assert stored.coverage==((START,today-timedelta(days=1)),) and max(stored.rows)==END


def test_an_unusable_calendar_does_not_fail_a_today_ended_batch(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    def broken(request):
        raise RuntimeError('calendar exploded')
    source.get_trading_dates=broken
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=False)
    result=data.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        tuple(START+timedelta(days=i) for i in range(5))+(today,))
    # A cold cache seeds itself from the exact original request, calendar or not.
    assert [r for name,r in source.calls if name=='bars']==[request]
    assert max(row.trade_date for row in
               repo.read(Partition('daily_bars','600000.SH'),START,today,Freshness('forever'),NOW).rows)==END


def test_an_unprovable_gap_over_stored_coverage_uses_the_original_request(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    p=Partition('daily_bars','600000.SH')
    repo.write((Write(p,(bar(START),bar(START+timedelta(days=1))),START,START+timedelta(days=1),True,NOW),
                Write(p,(bar(END),),END,END,True,NOW)))
    strict=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                          evidence=Observed(),adjustment=AdjustmentPolicy())
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=False)
    result=strict.daily_bars(request).require_all()
    assert len(result['600000.SH'].rows)==6
    assert source.calls[-1]==('bars',request)


def test_count_does_not_treat_first_cached_row_as_history_start(setup):
    source,_,data,_=setup
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.calls.clear()
    data.daily_bars(DailyBarsQuery(('600000.SH',),end=END,count=10,fill_data=False)).require_all()
    assert any(name=='bars' for name,_ in source.calls)


def test_default_fill_and_batch_order(setup):
    _,_,data,_=setup
    result=data.daily_bars(DailyBarsQuery(('B.SH','A.SH'),START,END))
    assert tuple(item.code for item in result.items)==('B.SH','A.SH')
    assert all(len(item.value.rows)==5 for item in result.items)


@pytest.mark.parametrize('counted', [False, True])
def test_daily_batches_keep_security_data_errors_and_partitions_separate(setup, counted):
    source,repo,data,now=setup
    original=source.get_daily_bars
    def distinct(request):
        result=original(request)
        return BatchResult(tuple(
            Failure(item.code,ItemError('MISSING_RESULT','missing security')) if item.code=='C.SH' else
            Success(item.code,DailyBarSeries(tuple(replace(row,close=10. if item.code=='B.SH' else 20.)
                                                   for row in item.value.rows),request.adjustment))
            for item in result.items))
    source.get_daily_bars=distinct
    request=DailyBarsQuery(('B.SH','A.SH','C.SH'),end=END,count=2,fill_data=False) if counted else (
        DailyBarsQuery(('B.SH','A.SH','C.SH'),START,END,fill_data=False))
    result=data.daily_bars(request)
    assert tuple(item.code for item in result.items)==request.codes
    assert [row.close for row in result.items[0].value.rows]==[10.]*(2 if counted else 5)
    assert [row.close for row in result.items[1].value.rows]==[20.]*(2 if counted else 5)
    assert isinstance(result.items[2],Failure) and result.items[2].code=='C.SH'
    assert sorted(query.codes for name,query in source.calls if name=='bars')==[
        ('A.SH',),('B.SH',),('C.SH',)]
    for code,close in (('B.SH',10.),('A.SH',20.)):
        stored=repo.read(Partition('daily_bars',code),START,END,Freshness('forever'),now[0])
        assert stored.rows and all(row.close==close for row in stored.rows)
    assert not repo.read(Partition('daily_bars','C.SH'),START,END,Freshness('forever'),now[0]).rows
    source.fail=True
    offline=data.daily_bars(replace(request,codes=('A.SH','B.SH'))).require_all()
    assert all(row.close==20. for row in offline['A.SH'].rows)
    assert all(row.close==10. for row in offline['B.SH'].rows)


def test_each_security_uses_its_own_listing_boundary(setup):
    source,_,data,_=setup
    first=START+timedelta(days=2)
    def details(request):
        return BatchResult(tuple(Success(code,replace(instrument(),listed_date=KnownDate(
            first if code=='A.SH' else START))) for code in request.codes))
    source.get_details=details
    result=data.daily_bars(DailyBarsQuery(('B.SH','A.SH'),START,END,fill_data=False)).require_all()
    assert result['B.SH'].rows[0].trade_date==START
    assert result['A.SH'].rows[0].trade_date==first


def test_count_reuses_confirmed_suffix_without_claiming_history_start(setup):
    source,_,data,_=setup
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.fail=True
    result=data.daily_bars(DailyBarsQuery(('600000.SH',),end=END,count=2,fill_data=False)).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(END-timedelta(days=1),END)


def test_future_calendar_rejected_even_with_cached_data(setup):
    _,_,data,_=setup
    with pytest.raises(ProviderError):
        data.trading_dates(TradingDatesRequest('SH',end=NOW.date()+timedelta(days=1)))


def test_a_window_beginning_without_a_bar_keeps_the_exact_source_request(setup):
    source,_,data,_=setup
    # Nothing on the window's first session: the source anchors such a beginning
    # itself, so the whole request stays on the source path.
    source.rows=(bar(END),)
    source.get_trading_dates=lambda request: tuple(START+timedelta(days=i) for i in range(5))
    request=DailyBarsQuery(('600000.SH',),START,END,fill_data=True)
    data.daily_bars(request).require_all()
    assert source.calls[-1]==('bars',request)


def test_observed_rows_do_not_leak_into_partial_hit_merge(setup):
    source,repo,data,_=setup
    middle=START+timedelta(days=2)
    p=Partition('daily_bars','600000.SH')
    repo.write((Write(p,(bar(START),),START,START,True,NOW),
                Write(p,(bar(middle,999.),),middle,middle,False,NOW)))
    source.rows=(bar(START),bar(END))
    result=data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()['600000.SH']
    assert tuple(row.trade_date for row in result.rows)==(START,END)


def test_trading_dates_rejects_future_start_with_unset_end(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    with pytest.raises(ProviderError) as exc:
        data.trading_dates(TradingDatesRequest('SH',start=today+timedelta(days=1),end=None))
    assert exc.value.category=='INVALID_ARGUMENTS'
