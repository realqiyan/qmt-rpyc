"""Shared contract terms with real BigQMT request grouping and an isolated SQLite store."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

import pytest

from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.contracts.common import CachedCodesRequest, RefreshRequest
from qmt_rpyc.contracts.options import ExpiryDatesRequest, OptionChainRequest
from qmt_rpyc.storage.policy import Freshness, StorageConfig
from qmt_rpyc.storage.providers import decorate
from qmt_rpyc.storage.repository import Repository

from tests.fixtures import service


ETF = '510050.SH'
EXPIRY = date(2026, 9, 23)
DATES = ExpiryDatesRequest(ETF)
CHAIN = OptionChainRequest(ETF, EXPIRY)


@pytest.fixture
def market(service, tmp_path):
    ctx = service._synthetic_context
    source = service._dispatcher.providers
    now = [datetime(2026, 9, 10, 1, tzinfo=timezone.utc)]
    source.options.market_date = lambda: now[0].date()
    codes = ['%08d.SHO' % (10000001 + i) for i in range(88)]
    original = ctx.get_option_detail_data
    changes = {}
    calls = Counter()
    reads = []
    request = service._connection_mgr.transport.request

    def counted(operation, args, **kwargs):
        calls[operation] += 1
        if operation == 'option_details':
            reads.extend(args['codes'])
        return request(operation, args, **kwargs)

    service._connection_mgr.transport.request = counted
    ctx.get_option_undl_data = lambda underlying: list(codes) if underlying else {ETF: list(codes)}
    ctx.get_option_detail_data = lambda code: dict(original(code), **changes.get(code, {}))
    cfg = StorageConfig.from_config({}, tmp_path)
    repo = Repository(cfg.path, cfg.source_scope)
    try:
        options = decorate(source, repo, cfg.policies, clock=lambda: now[0]).options
        yield SimpleNamespace(options=options, source=source, repo=repo, policies=cfg.policies,
                              now=now, codes=codes, calls=calls, reads=reads, changes=changes)
    finally:
        repo.close()


def test_first_expiry_chain_and_details_share_a_single_discovery(market):
    options = market.options
    assert options.get_expiry_dates(DATES).dates == (EXPIRY,)
    chain = options.get_option_chain(CHAIN)
    assert chain.contract_codes == tuple(market.codes)
    details = options.get_contract_details(CachedCodesRequest(chain.contract_codes)).require_all()
    assert all(v.expiry_date == EXPIRY and v.name == 'TestStock' for v in details.values())
    assert market.calls == {'option_codes': 1, 'option_details': 6}
    assert market.reads == market.codes


def test_new_membership_only_reads_missing_contracts_and_drops_removed_codes(market):
    options = market.options
    assert options.get_option_chain(CHAIN).contract_codes == tuple(market.codes)
    market.source.options.cache.clear()
    market.codes.pop(0)
    market.codes.append('20000000.SHO')
    market.calls.clear()
    market.reads.clear()
    assert options.get_option_chain(CHAIN).contract_codes == tuple(market.codes)
    assert market.calls == {'option_codes': 1, 'option_details': 1}
    assert market.reads == ['20000000.SHO']


def test_forced_expiry_refresh_bypasses_cached_terms_and_updates_chain(market):
    code = market.codes[0]
    options = market.options
    options.get_contract_details(CachedCodesRequest((code,))).require_all()
    market.changes[code] = {'ExpireDate': 20261028, 'OptUnit': 12000}
    dates = options.get_expiry_dates(ExpiryDatesRequest(ETF, refresh=True))
    assert dates.dates == (EXPIRY, date(2026, 10, 28))
    assert code not in options.get_option_chain(CHAIN).contract_codes
    assert options.get_contract_details(CachedCodesRequest((code,))).require_all()[code].contract_unit == 12000
    assert market.calls['option_codes'] == 1


def test_partial_terms_do_not_block_discovery_or_poison_details(market):
    code = market.codes[0]
    market.changes[code] = {'OptUnit': 0}
    assert market.options.get_expiry_dates(DATES).dates == (EXPIRY,)
    market.reads.clear()
    market.changes.clear()
    market.options.get_contract_details(CachedCodesRequest(tuple(market.codes))).require_all()
    assert market.reads == [code]


def test_discovery_can_reuse_terms_after_restart_but_not_expired_terms(market):
    options = market.options
    options.get_contract_details(CachedCodesRequest(tuple(market.codes))).require_all()
    market.source.options.cache.clear()
    restarted = decorate(market.source, market.repo, market.policies, clock=lambda: market.now[0]).options
    market.reads.clear()
    assert restarted.get_option_chain(CHAIN).contract_codes == tuple(market.codes)
    assert not market.reads
    market.now[0] += timedelta(days=1)
    assert restarted.get_option_chain(CHAIN).contract_codes == tuple(market.codes)
    assert market.reads == market.codes


def test_expired_expiry_snapshot_rereads_membership_even_when_chain_is_warm(market):
    market.options.data.policies = dict(market.policies, option_expiry_dates=Freshness('ttl', 1))
    assert market.options.get_expiry_dates(DATES).dates == (EXPIRY,)
    market.codes.clear()
    market.now[0] += timedelta(seconds=2)
    assert market.options.get_expiry_dates(DATES).dates == ()
    assert market.options.get_option_chain(CHAIN).contract_codes == ()
    assert market.calls['option_codes'] == 2


def test_expiry_and_chain_share_new_members_after_discovery_ttl(market):
    options = market.options
    options.get_expiry_dates(DATES)
    market.source.options.cache.clear()
    added = '20000000.SHO'
    market.codes.append(added)
    market.changes[added] = {'ExpireDate': 20261028}
    new = date(2026, 10, 28)
    assert options.get_option_chain(OptionChainRequest(ETF, new)).contract_codes == (added,)
    assert options.get_expiry_dates(DATES).dates == (EXPIRY, new)
    assert market.calls['option_codes'] == 2


def test_partial_refreshed_record_cannot_resurrect_obsolete_expiry(market):
    options = market.options
    code = market.codes[0]
    options.get_contract_details(CachedCodesRequest((code,))).require_all()
    market.changes[code] = {'ExpireDate': 20261028, 'OptUnit': 0}
    new = date(2026, 10, 28)
    assert new in options.get_expiry_dates(ExpiryDatesRequest(ETF, refresh=True)).dates
    market.source.options.cache.clear()
    market.changes[code]['OptUnit'] = 12000
    market.reads.clear()
    assert options.get_option_chain(OptionChainRequest(ETF, new)).contract_codes == (code,)
    assert market.reads == [code]
    assert options.get_contract_details(CachedCodesRequest((code,))).require_all()[code].contract_unit == 12000


def test_failed_discovery_does_not_publish_partial_terms(market):
    market.changes[market.codes[-1]] = {'OptUndlCode': 'other'}
    with pytest.raises(ValueError, match='underlying mismatch'):
        market.options.get_expiry_dates(DATES)
    market.reads.clear()
    market.options.get_contract_details(CachedCodesRequest((market.codes[0],))).require_all()
    assert market.reads == market.codes[:1]


def test_bridge_change_while_reading_cached_terms_does_not_publish_expiries(market, service, monkeypatch):
    market.options.get_contract_details(CachedCodesRequest(tuple(market.codes))).require_all()
    read = market.repo.read_many

    def disconnect(*args):
        result = read(*args)
        service._connection_mgr.transport.invalidate()
        return result

    monkeypatch.setattr(market.repo, 'read_many', disconnect)
    for _ in range(2):
        with pytest.raises(ProviderError) as failure:
            market.options.get_expiry_dates(DATES)
        assert failure.value.category == 'NOT_CONNECTED'


@pytest.mark.parametrize('scan_first', [False, True])
def test_directory_scan_neither_consumes_nor_publishes_chain_terms(market, monkeypatch, scan_first):
    entered, release = Event(), Event()
    reader = market.source.options.reader
    original = reader.get_option_codes
    code = market.codes[0]
    market.codes[:] = [code]
    market.options.get_contract_details(CachedCodesRequest((code,))).require_all()
    market.changes[code] = {'ExpireDate': 20261028, 'OptUnit': 12000}

    def delay_first(underlying):
        codes = original(underlying)
        if not entered.is_set():
            entered.set()
            assert release.wait(3)
        return codes

    monkeypatch.setattr(reader, 'get_option_codes', delay_first)

    def scan():
        return market.source.instruments.list_option_underlyings(RefreshRequest(refresh=True))

    def expiry():
        return market.options.get_expiry_dates(ExpiryDatesRequest(ETF, refresh=True)).dates

    first, second = (scan, expiry) if scan_first else (expiry, scan)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(first)
        assert entered.wait(1)
        try:
            answer = second()
        finally:
            release.set()
        assert {pending.result(), answer} == {(ETF,), (date(2026, 10, 28),)}
    assert market.calls['option_codes'] == 2
    assert market.options.get_option_chain(CHAIN).contract_codes == ()
    assert market.options.get_contract_details(CachedCodesRequest((code,))).require_all()[code].contract_unit == 12000
    assert market.calls['option_codes'] == 2


@pytest.mark.parametrize('previous', ['complete', 'partial', 'expired'])
def test_explicit_term_correction_rechecks_membership_without_rescanning_terms(market, previous):
    options = market.options
    code = market.codes[0]
    if previous == 'partial':
        market.changes[code] = {'OptUnit': 0}
    elif previous == 'expired':
        options.data.policies = dict(market.policies, option_contracts=Freshness('ttl', 60))
    options.get_expiry_dates(DATES)
    if previous == 'expired':
        market.now[0] += timedelta(seconds=61)
    market.changes[code] = {'ExpireDate': 20261028}
    market.reads.clear()
    terms = options.get_contract_details(CachedCodesRequest((code,), refresh=True)).require_all()
    new = terms[code].expiry_date
    assert new == date(2026, 10, 28)
    assert code not in options.get_option_chain(CHAIN).contract_codes
    assert options.get_option_chain(OptionChainRequest(ETF, new)).contract_codes == (code,)
    assert options.get_expiry_dates(DATES).dates == (EXPIRY, new)
    expected_reads = market.codes if previous == 'expired' else [code]
    assert market.reads == expected_reads
    assert market.calls['option_codes'] == 2


@pytest.mark.parametrize('via', ['details', 'chain', 'expiry', 'both_warm'])
def test_corrected_underlying_drops_old_grouping(market, service, via):
    code = market.codes[0]
    other = '510300.SH'
    market.codes[:] = [code]
    market.changes[code] = {'OptUnit': 0}
    options = market.options
    assert options.get_expiry_dates(DATES).dates == (EXPIRY,)
    new_chain = OptionChainRequest(other, EXPIRY)
    if via == 'both_warm':
        service._synthetic_context.get_option_undl_data = lambda ticker: []
        assert options.get_option_chain(new_chain).contract_codes == ()
    service._synthetic_context.get_option_undl_data = lambda ticker: [code] if ticker == other else []
    market.changes[code] = {'OptUndlCode': '510300'}
    if via in ('details', 'both_warm'):
        terms = options.get_contract_details(CachedCodesRequest((code,), refresh=via == 'details')).require_all()
        assert terms[code].underlying == other
    elif via == 'chain':
        assert options.get_option_chain(new_chain).contract_codes == (code,)
    else:
        assert options.get_expiry_dates(ExpiryDatesRequest(other, refresh=True)).dates == (EXPIRY,)
    assert options.get_option_chain(CHAIN).contract_codes == ()
    assert options.get_expiry_dates(DATES).dates == ()
    assert options.get_option_chain(new_chain).contract_codes == (code,)
