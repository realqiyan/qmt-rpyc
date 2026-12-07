"""Persistent storage adjustment derivation, dividend events, and fallback rules."""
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
from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage, QmtCoverage
from qmt_rpyc.contracts.common import BatchResult, CachedCodesRequest, Failure, ItemError, RefreshRequest, Success
from qmt_rpyc.contracts.financials import BalanceRecord, FinancialQuery, FinancialReports
from qmt_rpyc.contracts.instruments import DatePlaceholder, Instrument, KnownDate
from qmt_rpyc.contracts.market import DailyBar, DailyBarSeries, DailyBarsQuery, TradingDatesRequest
from qmt_rpyc.contracts.operations import OPERATIONS
from qmt_rpyc.contracts.options import ExpiryDates, ExpiryDatesRequest, OptionContract
from qmt_rpyc.contracts.reference import DividendEvent, DividendQuery
from qmt_rpyc.contracts.system import Capabilities, Capability
from qmt_rpyc.storage.adjustment import AdjustmentPolicy, midnight
from qmt_rpyc.storage.coverage import ConservativeEvidence, Evidence, gaps
from qmt_rpyc.storage.policy import SHANGHAI, Freshness, StorageConfig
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


def test_refresh_adjustment_failure_does_not_publish_partial_dependencies(setup):
    source,repo,data,_=setup
    event=DividendEvent(END,datetime(2026,9,25,tzinfo=timezone.utc),.9,1.,0.,0.,0.,0.,0.)
    source.events=(event,)
    query=DailyBarsQuery(('600000.SH',),START,END,adjustment='back',fill_data=False)
    first=data.daily_bars(query).require_all()['600000.SH']
    assert first.rows[-1].close==11.
    source.events=(replace(event,interest=2.),)
    original=source.get_daily_bars
    source.get_daily_bars=lambda r: BatchResult((Failure(r.codes[0],ItemError('SOURCE_ERROR','failed')),))
    assert data.daily_bars(replace(query,refresh=True)).items[0].status=='error'
    snapshot=repo.read(Partition('dividend_events','600000.SH'),date.min,NOW.date(),Freshness('forever'),NOW)
    assert snapshot.rows[0].interest==1.
    source.get_daily_bars=original
    refreshed=data.daily_bars(replace(query,refresh=True)).require_all()['600000.SH']
    assert refreshed.rows[-1].close==12.
    assert len([r for name,r in source.calls if name=='events'])==3


def test_same_day_events_reused_but_next_day_failure_rejects_adjustment(setup):
    source,_,data,now=setup
    query=DailyBarsQuery(('600000.SH',),START,END,adjustment='back',fill_data=False)
    data.daily_bars(query).require_all()
    source.fail=True
    data.daily_bars(query).require_all()
    now[0]+=timedelta(days=1)
    assert data.daily_bars(query).items[0].status=='error'
    assert data.daily_bars(replace(query,adjustment='none')).items[0].status=='ok'


def test_a_cold_adjusted_request_reads_the_unadjusted_series_and_seeds(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    week=tuple(START+timedelta(days=i) for i in range(5))
    source.rows=(replace(bar(START,close=5.192),open_interest=15),bar(END,close=1.015),bar(today,close=11.))
    source.get_trading_dates=lambda request: tuple(
        day for day in week+(today,) if not request.start or day>=request.start)
    request=DailyBarsQuery(('600000.SH',),START,today,adjustment='back',fill_data=True)
    source.calls.clear()
    assert len(data.daily_bars(request).require_all()['600000.SH'].rows)==6
    # A request the bridge can reproduce reads the unadjusted series, whatever
    # adjustment and filling it was asked for, and the stored bars seed the cache.
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,adjustment='none',fill_data=False)]
    snapshot=repo.read(Partition('daily_bars','600000.SH'),date.min,date.max,Freshness('forever'),now[0])
    assert snapshot.coverage==((START,today-timedelta(days=1)),)
    assert tuple(row.trade_date for row in snapshot.rows)==(START,END)


@pytest.mark.parametrize('adjustment', ['front', 'back', 'front_ratio', 'back_ratio'])
def test_a_verified_adjustment_splices_the_confirmed_history(setup, adjustment):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.rows+=(bar(today,close=11.),)
    source.calls.clear()
    request=DailyBarsQuery(('600000.SH',),START,today,adjustment=adjustment)
    result=data.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        tuple(START+timedelta(days=i) for i in range(5))+(today,))
    # The verified derivation is reproduced locally from the unproven tail alone.
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,start=END+timedelta(days=1),count=None,adjustment='none',fill_data=False)]


def test_event_cutoff_excludes_later_dividends(setup):
    source,_,data,_=setup
    days=tuple(START+timedelta(days=i) for i in range(5))
    source.rows=tuple(bar(day) for day in days)
    source.events=(
        DividendEvent(START+timedelta(days=1),NOW,2.,0.,0.,0.,0.,0.,0.),
        DividendEvent(START+timedelta(days=3),NOW,3.,0.,0.,0.,0.,0.,0.),
    )
    request=DailyBarsQuery(('600000.SH',),START,END,adjustment='front_ratio',fill_data=False)
    assert [row.close for row in data.daily_bars(request).require_all()['600000.SH'].rows]==[
        10/2/3,10/3,10/3,10.,10.]
    # Capping the event set at the second day drops the later third-day event.
    cut=replace(request,event_cutoff=START+timedelta(days=2))
    assert [row.close for row in data.daily_bars(cut).require_all()['600000.SH'].rows]==[
        5.,10.,10.,10.,10.]


def test_event_cutoff_with_underivable_adjustment_fails(setup):
    source,_,data,_=setup
    source.events=(DividendEvent(END,NOW,.9,1.,0.,0.,0.,0.,1.),)
    cutoff=DailyBarsQuery(('600000.SH',),START,END,adjustment='back',fill_data=False,event_cutoff=END)
    item=data.daily_bars(cutoff).items[0]
    assert isinstance(item,Failure)
    assert item.error.error_type=='SOURCE_ERROR'
    assert 'event_cutoff' in item.error.message


def test_event_cutoff_derives_without_reusable_event_coverage(setup):
    source,repo,data,now=setup
    days=tuple(START+timedelta(days=i) for i in range(5))
    source.rows=tuple(bar(day) for day in days)
    source.events=(DividendEvent(START+timedelta(days=1),NOW,2.,0.,0.,0.,0.,0.,0.),)
    # The real QmtCoverage never attests reusable dividend coverage. A cutoff
    # request must still derive from the events read for this request instead of
    # failing or asking the source for a latest-anchored answer.
    real=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                        evidence=QmtCoverage(source,clock=lambda:now[0]))
    cutoff=DailyBarsQuery(('600000.SH',),START,END,adjustment='front_ratio',fill_data=False,event_cutoff=END)
    result=real.daily_bars(cutoff).require_all()['600000.SH']
    assert [row.close for row in result.rows]==[5.,10.,10.,10.,10.]


def test_an_unverified_event_keeps_the_exact_original_request(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    # A gugai event is the case the local formula never claims.
    source.events=(DividendEvent(END,datetime(2026,9,25,tzinfo=timezone.utc),.9,1.,0.,0.,0.,0.,1.),)
    request=DailyBarsQuery(('600000.SH',),START,today,adjustment='back')
    source.calls.clear()
    result=data.daily_bars(request).require_all()
    assert len(result['600000.SH'].rows)==6
    assert [r for name,r in source.calls if name=='bars']==[request]


@pytest.mark.parametrize('end', [END, NOW.astimezone(SHANGHAI).date()])
def test_front_with_ordinary_events_reuses_complete_bars(setup, end):
    source,_,data,_=setup
    if end>END:
        source.rows+=(bar(end,11.),)
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.events=(DividendEvent(END,NOW,.9,1.,0.,0.,0.,0.,0.),)
    source.calls.clear()
    request=DailyBarsQuery(('600000.SH',),START,end,adjustment='front',fill_data=False)
    result=data.daily_bars(request).require_all()['600000.SH']
    assert all(row.close==9. for row in result.rows if row.trade_date<END)
    assert all(row.close==10. for row in result.rows if row.trade_date==END)
    expected=[] if end==END else [replace(request,start=END+timedelta(days=1),adjustment='none')]
    assert [query for name,query in source.calls if name=='bars']==expected
    if end==END:
        source.fail=True
        assert data.daily_bars(request).require_all()['600000.SH']==result
        assert data.daily_bars(replace(request,event_cutoff=END)).require_all()['600000.SH']==result


@pytest.mark.parametrize('fill_data', [False, True])
@pytest.mark.parametrize('refresh', [False, True])
def test_front_missing_sessions_keeps_the_exact_source_answer(setup, fill_data, refresh):
    source,repo,data,now=setup
    source.rows=(bar(START),bar(END))
    sessions=tuple(START+timedelta(days=i) for i in range(5))
    source.get_trading_dates=lambda request: tuple(day for day in sessions
        if (not request.start or day>=request.start) and (not request.end or day<=request.end))
    source.events=(DividendEvent(START+timedelta(days=1),NOW,.9,1.,0.,0.,0.,0.,0.),)
    original=source.get_daily_bars
    def source_front(request):
        result=original(request)
        if request.adjustment!='front':
            return result
        rows=tuple(bar(day,123.) for day in (sessions if request.fill_data else (START,END)))
        return BatchResult(tuple(Success(code,DailyBarSeries(rows,'front')) for code in request.codes))
    source.get_daily_bars=source_front
    data.evidence=BigQmtCoverage(source,clock=lambda:now[0])
    request=DailyBarsQuery(('600000.SH',),START,END,adjustment='front',fill_data=fill_data,refresh=refresh)
    result=data.daily_bars(request).require_all()['600000.SH']
    assert all(row.close==123. for row in result.rows)
    assert [query for name,query in source.calls if name=='bars']==[
        replace(request,adjustment='none',fill_data=False),request]
    assert repo.read(Partition('daily_bars','600000.SH'),START,END,Freshness('forever'),now[0]).coverage==()
    previous_bars=repo.read(Partition('daily_bars','600000.SH'),START,END,Freshness('forever'),now[0])
    previous_events=repo.read(Partition('dividend_events','600000.SH'),date.min,date.max,
                              Freshness('forever'),now[0],state='adjustment')
    source.rows=(bar(START,42.),bar(END,42.))
    source.events=(replace(source.events[0],interest=2.),)
    source.calls.clear()
    # A cutoff cannot substitute the latest-anchored native answer for an unsafe derivation.
    cutoff=data.daily_bars(replace(request,event_cutoff=END,refresh=True)).items[0]
    assert isinstance(cutoff,Failure) and 'event_cutoff' in cutoff.error.message
    assert all(query.adjustment=='none' for name,query in source.calls if name=='bars')
    assert repo.read(Partition('daily_bars','600000.SH'),START,END,Freshness('forever'),now[0])==previous_bars
    assert repo.read(Partition('dividend_events','600000.SH'),date.min,date.max,
                     Freshness('forever'),now[0],state='adjustment')==previous_events


def test_front_calendar_failure_falls_back_to_the_source(setup):
    source,_,data,_=setup
    source.events=(DividendEvent(END,NOW,.9,1.,0.,0.,0.,0.,0.),)
    def unavailable(request):
        raise ProviderError('NOT_CONNECTED','calendar','calendar unavailable')
    source.get_trading_dates=unavailable
    request=DailyBarsQuery(('600000.SH',),START,END,adjustment='front',fill_data=False)
    result=data.daily_bars(request).require_all()['600000.SH']
    assert all(row.close==10. for row in result.rows)
    assert [query for name,query in source.calls if name=='bars']==[
        replace(request,adjustment='none'),request]


def test_front_ignores_events_outside_its_requested_window(setup):
    source,_,data,_=setup
    source.events=(DividendEvent(START,NOW,.9,1.,0.,0.,0.,0.,0.),)
    request=DailyBarsQuery(('600000.SH',),START,END,adjustment='front',fill_data=False)
    assert all(row.close==10. for row in data.daily_bars(request).require_all()['600000.SH'].rows)
    assert [query.adjustment for name,query in source.calls if name=='bars']==['none']


def test_a_counted_adjusted_request_with_events_answers(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    source.events=(DividendEvent(END,datetime(2026,9,25,tzinfo=timezone.utc),.9,1.,0.,0.,0.,0.,0.),)
    # A counted request carries no beginning of its own, which the event filter needs.
    request=DailyBarsQuery(('600000.SH',),end=today,count=3,adjustment='front')
    result=data.daily_bars(request).require_all()
    assert len(result['600000.SH'].rows)==3


@pytest.mark.parametrize('adjustment', ['front', 'front_ratio'])
def test_count_front_ignores_gugai_before_cached_suffix(setup, adjustment):
    source,_,data,_=setup
    source.events=(
        DividendEvent(START-timedelta(days=100),NOW,.9,1.,0.,0.,0.,0.,1.),
        DividendEvent(END,NOW,.9,1.,0.,0.,0.,0.,0.),
    )
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    request=DailyBarsQuery(('600000.SH',),end=END,count=2,adjustment=adjustment,fill_data=False)
    adjusted_close=9. if adjustment=='front' else 10./.9
    expected=DailyBarSeries((bar(END-timedelta(days=1),adjusted_close),bar(END)),adjustment)
    source.calls.clear()
    for _ in range(2):
        assert data.daily_bars(request).require_all()['600000.SH']==expected
    assert not [query for name,query in source.calls if name=='bars']
    source.fail=True
    source.calls.clear()
    assert data.daily_bars(request).require_all()['600000.SH']==expected
    assert data.daily_bars(replace(request,event_cutoff=END)).require_all()['600000.SH']==expected
    assert source.calls==[]


def test_adjustment_ratio_direction_and_multiple_affine_events():
    events=(DividendEvent(START+timedelta(days=1),NOW,1.25,2.,0.,0.,0.,0.,0.),
            DividendEvent(END,NOW+timedelta(seconds=1),2.,0.,1.,0.,0.,0.,0.))
    policy=AllModes()
    before=bar(START,10.)
    assert policy.derive((before,),events,'front')[0].close==4.
    assert policy.derive((before,),events,'front_ratio')[0].close==4.
    after=bar(END,4.)
    assert policy.derive((after,),events,'back')[0].close==10.
    assert policy.derive((after,),events,'back_ratio')[0].close==10.


def test_bounded_dividend_query_does_not_poison_adjustment_state_or_history(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    ev_old=DividendEvent(date(2024,6,15),midnight(date(2024,6,15)),.9,1.,0.,0.,0.,0.,0.)
    ev_recent=DividendEvent(START+timedelta(days=2),midnight(START+timedelta(days=2)),.9,1.,0.,0.,0.,0.,0.)
    source.events=(ev_old,ev_recent)
    real=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                        evidence=BigQmtCoverage(source,clock=lambda:now[0]),adjustment=AdjustmentPolicy())
    # Cache unadjusted daily bars so adjusted daily_bars derives locally from cached events.
    real.daily_bars(DailyBarsQuery(('600000.SH',),START,END,adjustment='none',fill_data=False)).require_all()
    # Bounded queries with end >= today (including start >= today) must not set cache_state='adjustment'.
    assert real.dividends(DividendQuery('600000.SH',start=date(2025,1,1)))==(ev_recent,)
    assert real.dividends(DividendQuery('600000.SH',start=today))==()
    # Unbounded query on the same day must still fetch and return the 2024 event.
    assert real.dividends(DividendQuery('600000.SH'))==(ev_old,ev_recent)
    # Adjusted daily bars must also derive using the full event history (including 2024).
    source.fail=True
    adjusted=real.daily_bars(DailyBarsQuery(('600000.SH',),START,END,adjustment='back',fill_data=False)).require_all()['600000.SH']
    assert adjusted.rows[0].close!=10. and adjusted.rows[0].close!=adjusted.rows[-1].close


def test_legacy_dividend_coverage_tail_is_cleared_on_reusable_write(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    p=Partition('dividend_events','600000.SH')
    # Simulate a legacy v0.9.2 cache row covering [date.min, date.max].
    repo.write((Write(p,(),date.min,date.max,True,NOW,'adjustment'),))
    ev=DividendEvent(START,midnight(START),1.,0.,0.,0.,0.,0.,1.)
    repo.write((Write(p,(ev,),date.min,date.max,True,NOW,'adjustment',coverage_end=today-timedelta(days=1)),))
    # Coverage must end at yesterday; no [today, date.max] tail should remain.
    stored=repo.read(p,date.min,date.max,Freshness('forever'),NOW)
    assert stored.coverage==((date.min,today-timedelta(days=1)),)
