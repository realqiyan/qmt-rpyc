"""Persistent storage suspension gap filling, financial views, and detail caching."""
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


def test_financial_date_views_and_same_basis_other_ranges_are_invalidated(setup):
    source,repo,data,_=setup
    query=FinancialQuery(('600000.SH',),('Balance',),START,END)
    assert data.financials(query).items[0].status=='ok'
    p=Partition('Balance','600000.SH','report_time')
    assert repo.read(p,START,END,Freshness('forever'),NOW).coverage
    alternate=replace(query,date_basis='announce_time')
    data.financials(alternate).require_all()
    assert not repo.read(p,START,END,Freshness('forever'),NOW).coverage
    p=replace(p,basis='announce_time')
    later=END+timedelta(days=1)
    source.balance=(replace(source.balance[0],m_anntime=later),)
    data.financials(replace(alternate,start=later,end=later)).require_all()
    snapshot=repo.read(p,START,later,Freshness('forever'),NOW)
    assert snapshot.coverage==((later,later),)
    assert not any(a<=START<=b for a,b in snapshot.coverage)


def test_a_filled_gap_free_request_is_stored_as_raw_bars_and_reused(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    real=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                        evidence=QmtCoverage(source,clock=lambda:now[0]),adjustment=AdjustmentPolicy())
    request=DailyBarsQuery(('600000.SH',),START,today,fill_data=True)
    source.calls.clear()
    result=real.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        tuple(START+timedelta(days=i) for i in range(5))+(today,))
    # The bridge reads the unadjusted series itself and fills it locally, so what the
    # source is asked for is the raw window.
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,start=START,end=today,adjustment='none',fill_data=False)]
    assert repo.read(Partition('daily_bars','600000.SH'),date.min,date.max,
                     Freshness('forever'),now[0]).coverage==((START,today-timedelta(days=1)),)
    source.calls.clear()
    result=real.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        tuple(START+timedelta(days=i) for i in range(5))+(today,))
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,start=today,count=None,adjustment='none',fill_data=False)]


def test_a_counted_request_derives_a_filled_series_and_trims_it(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    week=tuple(START+timedelta(days=i) for i in range(5))
    source.rows=(replace(bar(START,close=5.192),open_interest=15),bar(END,close=1.015),bar(today,close=11.))
    source.get_trading_dates=lambda request: tuple(
        day for day in week+(today,) if not request.start or day>=request.start)
    request=DailyBarsQuery(('600000.SH',),end=today,count=3,fill_data=True)
    source.calls.clear()
    result=data.daily_bars(request).require_all()['600000.SH']
    assert len(result.rows)==3
    # The unadjusted counted read is enough: the bridge fills it and trims to the count.
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,adjustment='none',fill_data=False)]


def test_a_future_bound_keeps_the_source_answer(setup):
    source,repo,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    request=DailyBarsQuery(('600000.SH',),START,today+timedelta(days=5),fill_data=True)
    source.calls.clear()
    assert len(data.daily_bars(request).require_all()['600000.SH'].rows)==6
    assert [r for name,r in source.calls if name=='bars']==[request]


def test_a_counted_filled_request_reuses_the_proven_suffix(setup):
    source,repo,data,now=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    real=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                        evidence=QmtCoverage(source,clock=lambda:now[0]),adjustment=AdjustmentPolicy())
    request=DailyBarsQuery(('600000.SH',),end=today,count=3,fill_data=True)
    result=real.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        END-timedelta(days=1),END,today)
    # A counted unadjusted read is locally reproducible, so the suffix it proves is
    # reused and only the live day is read again.
    assert repo.read(Partition('daily_bars','600000.SH'),date.min,date.max,
                     Freshness('forever'),now[0]).coverage==((END-timedelta(days=1),today-timedelta(days=1)),)
    source.calls.clear()
    result=real.daily_bars(request).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(
        END-timedelta(days=1),END,today)
    assert [r for name,r in source.calls if name=='bars']==[
        replace(request,start=today,end=today,count=None,adjustment='none',fill_data=False)]


def test_refresh_financial_failure_preserves_both_rows_and_coverage(setup):
    source,repo,data,_=setup
    request=FinancialQuery(('600000.SH',),('Balance',),START,END)
    first=data.financials(request).require_all()
    source.report_failure=True
    assert data.financials(replace(request,refresh=True)).items[0].status=='error'
    assert data.financials(request).require_all()==first


def test_a_suspension_gap_is_filled_locally_from_the_previous_close(setup):
    source,_,data,_=setup
    source.rows=(replace(bar(START,close=5.192),open_interest=15),bar(END,close=1.015))
    source.get_trading_dates=lambda request: tuple(START+timedelta(days=i) for i in range(5))
    request=DailyBarsQuery(('600000.SH',),START,END,fill_data=True)
    result=data.daily_bars(request).require_all()['600000.SH']
    assert tuple(row.trade_date for row in result.rows)==tuple(START+timedelta(days=i) for i in range(5))
    # The source is asked for real bars only; the suspended sessions carry the
    # previous row forward in the shape the deployed source itself uses.
    assert [r for name,r in source.calls if name=='bars']==[replace(request,adjustment='none',fill_data=False)]
    filled=tuple(row for row in result.rows if row.trade_date not in (START,END))
    assert len(filled)==3
    for row in filled:
        assert (row.open,row.high,row.low,row.close)==(5.192,)*4
        assert (row.previous_close,row.volume,row.turnover,row.settlement_price)==(0.,0,0.,0.)
        assert row.source_suspension_flag==1 and row.open_interest==15
        assert row.source_time==midnight(row.trade_date)


def test_missing_sessions_do_not_freeze_later_downloaded_bars(setup):
    source,repo,data,now=setup
    source.rows=(replace(bar(START,close=5.192),open_interest=15),bar(END,close=1.015))
    source.get_trading_dates=lambda request: tuple(START+timedelta(days=i) for i in range(5))
    real=PersistentData(source.providers(),repo,data.policies,clock=lambda:now[0],
                        evidence=QmtCoverage(source,clock=lambda:now[0]),adjustment=AdjustmentPolicy())
    request=DailyBarsQuery(('600000.SH',),START,END,fill_data=False)
    result=real.daily_bars(request).require_all()['600000.SH']
    assert tuple(row.trade_date for row in result.rows)==(START,END)
    # No source evidence distinguishes suspension from not-yet-downloaded bars.
    assert repo.read(Partition('daily_bars','600000.SH'),START,END,
                     Freshness('forever'),now[0]).coverage==()
    source.rows=tuple(bar(START+timedelta(days=i),close=20.) for i in range(5))
    source.calls.clear()
    updated=real.daily_bars(request).require_all()['600000.SH']
    assert len(updated.rows)==5 and all(row.close==20. for row in updated.rows)
    assert any(name=='bars' for name,_ in source.calls)
    assert repo.read(Partition('daily_bars','600000.SH'),START,END,
                     Freshness('forever'),now[0]).coverage==((START,END),)
    source.fail=True
    # Only the subsequently complete window is safe to read offline.
    filled=real.daily_bars(replace(request,fill_data=True)).require_all()['600000.SH']
    assert tuple(row.trade_date for row in filled.rows)==tuple(START+timedelta(days=i) for i in range(5))
    assert all(row.close==20. for row in filled.rows)
    unfilled=real.daily_bars(request).require_all()['600000.SH']
    assert len(unfilled.rows)==5


def test_detail_cache_preserves_grouped_source_reads_and_only_fetches_misses(setup):
    source,_,data,_=setup
    data.details(CachedCodesRequest(('A','B'))).require_all()
    assert len(source.calls)==1 and source.calls[0][1].codes==('A','B')
    source.calls.clear()
    result=data.details(CachedCodesRequest(('C','B','A')))
    assert source.calls[0][1].codes==('C',)
    assert tuple(item.code for item in result.items)==('C','B','A')
