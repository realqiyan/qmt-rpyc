"""Persistent data invariants, using synthetic providers and real SQLite."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import sqlite3
import threading
import time

import pytest

from qmt_rpyc.adapters.interfaces import Providers
from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage, QmtCoverage
from qmt_rpyc.contracts.common import BatchResult, CachedCodesRequest, RefreshRequest, Success, Failure, ItemError
from qmt_rpyc.contracts.financials import FinancialQuery, FinancialReports, BalanceRecord
from qmt_rpyc.contracts.instruments import Instrument, KnownDate, DatePlaceholder
from qmt_rpyc.contracts.market import DailyBar, DailyBarSeries, DailyBarsQuery, TradingDatesRequest
from qmt_rpyc.contracts.options import ExpiryDates, ExpiryDatesRequest, OptionContract
from qmt_rpyc.contracts.reference import DividendEvent, DividendQuery
from qmt_rpyc.contracts.system import Capabilities, Capability
from qmt_rpyc.contracts.operations import OPERATIONS
from qmt_rpyc.storage.coverage import Evidence, ConservativeEvidence, gaps
from qmt_rpyc.storage.policy import Freshness, StorageConfig, SHANGHAI
from qmt_rpyc.storage.repository import Repository, Partition, Write
from qmt_rpyc.storage.service import PersistentData
from qmt_rpyc.storage.adjustment import AdjustmentPolicy, midnight
from qmt_rpyc.storage.providers import decorate

NOW = datetime(2026, 9, 29, 1, tzinfo=timezone.utc)
START, END = date(2026,9,21), date(2026,9,25)


def bar(day, close=10.):
    return DailyBar(day,None,close,close,close,close,close,100,1000.,0,0,0.)


def instrument(name='name'):
    return Instrument('SH','600000',name,DatePlaceholder('0'),KnownDate(START),DatePlaceholder('0'),1.,2.,100,None)


class Proven(ConservativeEvidence):
    """Synthetic source explicitly promises its generated finite universe."""
    def market_for(self, code):
        return 'SH'

    def assess(self, dataset, request, rows, start, end, calendar=None):
        return Evidence(True,'synthetic finite universe')


class Source:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.rows = tuple(bar(START+timedelta(days=i)) for i in range(5))
        self.events = ()
        self.balance = (BalanceRecord(START,START,1.,2.,3.,4.,5.),)
        self.report_failure = False
        self.name = 'name'

    def record(self, method, request):
        self.calls.append((method,request))
        if self.fail:
            raise ProviderError('NOT_CONNECTED',method,'offline')

    def get_details(self, request):
        self.record('details',request)
        return BatchResult(tuple(Success(code,instrument(self.name)) for code in request.codes))

    def get_contract_details(self, request):
        self.record('contracts',request)
        return BatchResult(tuple(Success(code,OptionContract('510050.SH','option','CALL',END,1.,10000)) for code in request.codes))

    def list_option_underlyings(self, request):
        self.record('underlyings',request)
        return ('510050.SH',)

    def get_expiry_dates(self, request):
        self.record('expiry',request)
        return ExpiryDates(NOW.astimezone(SHANGHAI).date(),(date(2026,10,28),))

    def get_trading_dates(self, request):
        self.record('calendar',request)
        return tuple(row.trade_date for row in self.rows if (not request.start or row.trade_date>=request.start)
                     and (not request.end or row.trade_date<=request.end))

    def get_dividend_events(self, request):
        self.record('events',request)
        return tuple(row for row in self.events if (not request.start or row.event_date>=request.start)
                     and (not request.end or row.event_date<=request.end))

    def get_daily_bars(self, request):
        self.record('bars',request)
        rows=tuple(row for row in self.rows if (not request.start or row.trade_date>=request.start)
                   and (not request.end or row.trade_date<=request.end))
        if request.count:
            rows=rows[-request.count:]
        return BatchResult(tuple(Success(code,DailyBarSeries(rows,request.adjustment)) for code in request.codes))

    def get_reports(self, request):
        self.record('reports',request)
        if self.report_failure:
            return BatchResult(tuple(Failure(code,ItemError('SOURCE_ERROR','failed')) for code in request.codes))
        field='m_timetag' if request.date_basis=='report_time' else 'm_anntime'
        rows=tuple(row for row in self.balance if (not request.start or getattr(row,field)>=request.start)
                   and (not request.end or getattr(row,field)<=request.end))
        values={name:(rows if name=='Balance' else ()) if name in request.tables else None
                for name in ('Balance','Income','CashFlow','Capital','PershareIndex')}
        return BatchResult(tuple(Success(code,FinancialReports(**values)) for code in request.codes))

    def providers(self):
        return Providers(self,self,self,self,self,self,self,
                         Capabilities({op:Capability(True,'synthetic',None) for op in OPERATIONS}))


class AllModes(AdjustmentPolicy):
    """Synthetic policy accepts every mode while retaining the gugai exclusion."""
    def supports(self, events, mode):
        return all(event.source_gugai == 0 for event in events)


@pytest.fixture
def setup(tmp_path):
    source=Source()
    config=StorageConfig.from_config({},tmp_path)
    repository=Repository(config.path,config.source_scope)
    now=[NOW]
    data=PersistentData(source.providers(),repository,config.policies,clock=lambda:now[0],
                        evidence=Proven(),adjustment=AdjustmentPolicy())
    return source,repository,data,now


def test_day_policy_uses_shanghai_midnight_not_24_hours():
    updated=datetime(2026,9,28,15,59,tzinfo=timezone.utc)
    assert Freshness('day').valid(updated,updated)
    assert not Freshness('day').valid(updated,updated+timedelta(minutes=2))
    assert not Freshness('forever').valid(updated,updated-timedelta(seconds=1))


@pytest.mark.parametrize('value',[True,0,-1,float('inf'),'bogus'])
def test_invalid_policy_is_rejected(value,tmp_path):
    with pytest.raises(ValueError):
        StorageConfig.from_config({'cache_policies':{'instruments':value}},tmp_path)


def test_snapshots_survive_restart_and_refresh_failure_keeps_old_data(setup):
    source,repo,data,now=setup
    request=CachedCodesRequest(('600000.SH',))
    assert data.details(request).require_all()['600000.SH'].name=='name'
    source.fail=True
    restarted=PersistentData(source.providers(),Repository(repo.path,repo.scope),data.policies,clock=lambda:now[0])
    assert restarted.details(request).items[0].status=='ok'
    assert restarted.details(replace(request,refresh=True)).items[0].status=='error'
    assert restarted.details(request).items[0].status=='ok'
    now[0]+=timedelta(days=1)
    assert restarted.details(request).items[0].status=='error'


def test_snapshot_replaces_collection_and_preserves_known_empty(setup):
    source,repo,data,now=setup
    assert data.underlyings(RefreshRequest())==('510050.SH',)
    source.list_option_underlyings=lambda request: ()
    assert data.underlyings(RefreshRequest(True))==()
    source.fail=True
    assert data.underlyings(RefreshRequest())==()


def test_business_tables_roundtrip_dates_and_nullable_fields(setup):
    _,repo,data,_=setup
    data.details(CachedCodesRequest(('600000.SH',)))
    with sqlite3.connect(repo.path) as db:
        row=db.execute('SELECT name,float_volume,created_date FROM instruments').fetchone()
        assert row[0]=='name' and row[1]==1.
        assert 'placeholder' in row[2]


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


def test_write_failure_after_partial_hit_returns_complete_memory_result(setup,monkeypatch):
    source,repo,data,_=setup
    query=DailyBarsQuery(('600000.SH',),START,START+timedelta(days=1),fill_data=False)
    data.daily_bars(query).require_all()
    monkeypatch.setattr(repo,'write',lambda writes:False)
    result=data.daily_bars(replace(query,end=END)).require_all()['600000.SH']
    assert len(result.rows)==5
    assert repo.read(Partition('daily_bars','600000.SH'),START,END,Freshness('forever'),NOW).coverage==((START,START+timedelta(days=1)),)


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


def test_refresh_deletes_retracted_rows_and_preserves_ttl_of_tails(setup):
    _,repo,_,_=setup
    p=Partition('daily_bars','600000.SH')
    old=NOW-timedelta(days=2)
    repo.write((Write(p,tuple(bar(START+timedelta(days=i)) for i in range(5)),START,END,True,old),))
    middle=START+timedelta(days=2)
    repo.write((Write(p,(),middle,middle,True,NOW),))
    snapshot=repo.read(p,START,END,Freshness('forever'),NOW)
    assert len(snapshot.rows)==4
    current=repo.read(p,START,END,Freshness('day'),NOW)
    assert current.coverage==((middle,middle),)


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


class Observed(ConservativeEvidence):
    """A source that attests nothing: rows are recorded, never claimed reusable."""
    def market_for(self, code):
        return 'SH'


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


def test_a_counted_adjusted_request_with_events_answers(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    source.rows+=(bar(today,close=11.),)
    source.events=(DividendEvent(END,datetime(2026,9,25,tzinfo=timezone.utc),.9,1.,0.,0.,0.,0.,0.),)
    # A counted request carries no beginning of its own, which the event filter needs.
    request=DailyBarsQuery(('600000.SH',),end=today,count=3,adjustment='front')
    result=data.daily_bars(request).require_all()
    assert len(result['600000.SH'].rows)==3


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


def test_concurrent_snapshot_misses_are_coalesced(setup):
    source,_,data,_=setup
    original=source.get_details
    def slow(request):
        time.sleep(.02)
        return original(request)
    source.get_details=slow
    request=CachedCodesRequest(('600000.SH',))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(lambda _:data.details(request),range(8)))
    assert all(result.items[0].status=='ok' for result in results)
    assert len(source.calls)==1
    assert not data.locks._entries


def test_corrupt_database_is_preserved_and_source_still_answers(tmp_path):
    path=tmp_path/'broken.sqlite';path.write_bytes(b'not a database')
    repo=Repository(path,'source')
    source=Source();policies=StorageConfig.from_config({},tmp_path).policies
    data=PersistentData(source.providers(),repo,policies,clock=lambda:NOW)
    assert data.details(CachedCodesRequest(('600000.SH',))).items[0].status=='ok'
    assert path.read_bytes()==b'not a database'
    assert repo.health()['degraded']
    source.fail=True
    assert data.details(CachedCodesRequest(('600000.SH',))).items[0].status=='error'


def test_transaction_failure_rolls_back_rows_and_coverage(setup):
    _,repo,_,_=setup
    p=Partition('daily_bars','600000.SH')
    assert repo.write((Write(p,(bar(START),),START,END,True,NOW),))
    good=Write(p,(bar(START,20.),),START,END,True,NOW)
    bad=Write(p,(bar(END+timedelta(days=1)),),START,END,True,NOW)
    assert not repo.write((good,bad))
    assert repo.read(p,START,END,Freshness('forever'),NOW).rows[0].close==10.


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


def test_unknown_schema_is_not_replaced(tmp_path):
    path=tmp_path/'future.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA user_version=999')
    repo=Repository(path,'source')
    assert repo.health()['degraded']
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0]==999


def test_count_reuses_confirmed_suffix_without_claiming_history_start(setup):
    source,_,data,_=setup
    data.daily_bars(DailyBarsQuery(('600000.SH',),START,END,fill_data=False)).require_all()
    source.fail=True
    result=data.daily_bars(DailyBarsQuery(('600000.SH',),end=END,count=2,fill_data=False)).require_all()
    assert tuple(row.trade_date for row in result['600000.SH'].rows)==(END-timedelta(days=1),END)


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


def test_numeric_ttl_changes_apply_without_rewriting_rows(setup):
    _,repo,data,now=setup
    p=Partition('instruments','600000.SH')
    data.details(CachedCodesRequest(('600000.SH',))).require_all()
    later=NOW+timedelta(hours=2)
    assert repo.read(p,date.min,date.max,Freshness('ttl',3600),later,'complete').state_updated is None
    assert repo.read(p,date.min,date.max,Freshness('ttl',10800),later,'complete').state_updated==NOW


def test_invalid_refresh_rejected_and_not_added_to_live_requests():
    from qmt_rpyc.contracts.common import CodesRequest
    from qmt_rpyc.transport.codec import decode
    with pytest.raises(ValueError):
        CachedCodesRequest(('600000.SH',),refresh=1)
    with pytest.raises(Exception):
        decode(CodesRequest,{'codes':['600000.SH'],'refresh':True})
    for op in ('reference.list_sectors','reference.get_sector_members','downloads.start_sectors'):
        assert op not in OPERATIONS


def test_store_failure_after_source_success_reports_degraded_health(setup,monkeypatch):
    _,repo,data,_=setup
    def fail(*args):
        raise sqlite3.OperationalError('disk full')
    monkeypatch.setattr(repo,'_write',fail)
    assert data.details(CachedCodesRequest(('600000.SH',))).items[0].status=='ok'
    assert repo.health()['write_failures']==1
    assert repo.health()['degraded']


def test_batch_failure_is_not_persisted_as_empty_success(setup):
    source,repo,data,_=setup
    def load(request):
        return BatchResult(tuple(Failure(code,ItemError('NOT_FOUND','absent')) if code=='BAD'
                                 else Success(code,instrument()) for code in request.codes))
    source.get_details=load
    result=data.details(CachedCodesRequest(('BAD','GOOD')))
    assert result.items[0].error.error_type=='NOT_FOUND'
    assert result.items[1].value.name=='name'
    snapshot=repo.read(Partition('instruments','BAD'),date.min,date.max,Freshness('day'),NOW,'complete')
    assert snapshot.state_updated is None


def test_dispatch_cache_hit_survives_source_capability_unavailable(setup):
    from qmt_rpyc.server.dispatch import Dispatcher
    from qmt_rpyc.transport.codec import dumps,loads
    from qmt_rpyc.contracts.operations import CONTRACT_VERSION
    source,repo,data,_=setup
    data.details(CachedCodesRequest(('600000.SH',))).require_all()
    original=source.providers()
    caps=dict(original.capabilities.operations)
    caps['instruments.get_details']=Capability(False,None,'source missing')
    wrapped=decorate(replace(original,capabilities=Capabilities(caps)),repo,data.policies,clock=lambda:NOW)
    def unavailable(request):
        raise AssertionError("unexpected trading call")
    trading=SimpleNamespace(**{name:unavailable for name in ("get_asset","list_positions","list_orders","submit_order","cancel_order")})
    dispatcher=Dispatcher(replace(wrapped,trading=trading))
    request=dict(contract_version=CONTRACT_VERSION,request_id='storage-test',operation='instruments.get_details',
                 payload={'codes':['600000.SH']})
    assert loads(dispatcher.call(dumps(request)))['data']['items'][0]['status']=='ok'
    request['payload']['refresh']=True
    assert loads(dispatcher.call(dumps(request)))['data']['items'][0]['status']=='error'


def test_refresh_financial_failure_preserves_both_rows_and_coverage(setup):
    source,repo,data,_=setup
    request=FinancialQuery(('600000.SH',),('Balance',),START,END)
    first=data.financials(request).require_all()
    source.report_failure=True
    assert data.financials(replace(request,refresh=True)).items[0].status=='error'
    assert data.financials(request).require_all()==first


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


def test_future_calendar_rejected_even_with_cached_data(setup):
    _,_,data,_=setup
    with pytest.raises(ProviderError):
        data.trading_dates(TradingDatesRequest('SH',end=NOW.date()+timedelta(days=1)))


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


def test_detail_cache_preserves_grouped_source_reads_and_only_fetches_misses(setup):
    source,_,data,_=setup
    data.details(CachedCodesRequest(('A','B'))).require_all()
    assert len(source.calls)==1 and source.calls[0][1].codes==('A','B')
    source.calls.clear()
    result=data.details(CachedCodesRequest(('C','B','A')))
    assert source.calls[0][1].codes==('C',)
    assert tuple(item.code for item in result.items)==('C','B','A')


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


def test_trading_dates_rejects_future_start_with_unset_end(setup):
    source,_,data,_=setup
    today=NOW.astimezone(SHANGHAI).date()
    with pytest.raises(ProviderError) as exc:
        data.trading_dates(TradingDatesRequest('SH',start=today+timedelta(days=1),end=None))
    assert exc.value.category=='INVALID_ARGUMENTS'
