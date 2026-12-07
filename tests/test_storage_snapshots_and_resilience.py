"""Persistent storage snapshots, freshness policy, concurrency, and failure resilience."""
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


def test_write_failure_after_partial_hit_returns_complete_memory_result(setup,monkeypatch):
    source,repo,data,_=setup
    query=DailyBarsQuery(('600000.SH',),START,START+timedelta(days=1),fill_data=False)
    data.daily_bars(query).require_all()
    monkeypatch.setattr(repo,'write',lambda writes:False)
    result=data.daily_bars(replace(query,end=END)).require_all()['600000.SH']
    assert len(result.rows)==5
    assert repo.read(Partition('daily_bars','600000.SH'),START,END,Freshness('forever'),NOW).coverage==((START,START+timedelta(days=1)),)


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


def test_unknown_schema_is_not_replaced(tmp_path):
    path=tmp_path/'future.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA user_version=999')
    repo=Repository(path,'source')
    assert repo.health()['degraded']
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0]==999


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
