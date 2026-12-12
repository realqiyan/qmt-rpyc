"""Shared synthetic providers and fixtures for persistent storage tests."""
from datetime import date, datetime, timedelta, timezone

import pytest

from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.adapters.interfaces import Providers
from qmt_rpyc.contracts.common import BatchResult, Failure, ItemError, Success
from qmt_rpyc.contracts.financials import BalanceRecord, FinancialReports
from qmt_rpyc.contracts.instruments import DatePlaceholder, Instrument, KnownDate
from qmt_rpyc.contracts.market import DailyBar, DailyBarSeries
from qmt_rpyc.contracts.operations import OPERATIONS
from qmt_rpyc.contracts.options import ExpiryDates, OptionContract
from qmt_rpyc.contracts.system import Capabilities, Capability
from qmt_rpyc.storage.adjustment import AdjustmentPolicy
from qmt_rpyc.adapters.storage_evidence import ConservativeEvidence, Evidence
from qmt_rpyc.market_time import SHANGHAI
from qmt_rpyc.storage.policy import StorageConfig
from qmt_rpyc.storage.repository import Repository
from qmt_rpyc.storage.service import PersistentData

NOW = datetime(2026, 9, 29, 1, tzinfo=timezone.utc)
START, END = date(2026, 9, 21), date(2026, 9, 25)


def bar(day, close=10.):
    return DailyBar(day, None, close, close, close, close, close, 100, 1000., 0, 0, 0.)


def instrument(name='name'):
    return Instrument('SH', '600000', name, DatePlaceholder('0'), KnownDate(START), DatePlaceholder('0'), 1., 2., 100, None)


class Proven(ConservativeEvidence):
    """Synthetic source explicitly promises its generated finite universe."""
    def market_for(self, code):
        return 'SH'

    def assess(self, dataset, request, rows, start, end, calendar=None):
        return Evidence(True, 'synthetic finite universe')


class Observed(ConservativeEvidence):
    """A source that attests nothing: rows are recorded, never claimed reusable."""
    def market_for(self, code):
        return 'SH'


class Source:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.rows = tuple(bar(START + timedelta(days=i)) for i in range(5))
        self.events = ()
        self.balance = (BalanceRecord(START, START, 1., 2., 3., 4., 5.),)
        self.report_failure = False
        self.name = 'name'

    def record(self, method, request):
        self.calls.append((method, request))
        if self.fail:
            raise ProviderError('NOT_CONNECTED', method, 'offline')

    def get_details(self, request):
        self.record('details', request)
        return BatchResult(tuple(Success(code, instrument(self.name)) for code in request.codes))

    def get_contract_details(self, request):
        self.record('contracts', request)
        return BatchResult(tuple(Success(code, OptionContract('510050.SH', 'option', 'CALL', END, 1., 10000)) for code in request.codes))

    def list_option_underlyings(self, request):
        self.record('underlyings', request)
        return ('510050.SH',)

    def get_expiry_dates(self, request):
        self.record('expiry', request)
        return ExpiryDates(NOW.astimezone(SHANGHAI).date(), (date(2026, 10, 28),))

    def get_trading_dates(self, request):
        self.record('calendar', request)
        return tuple(row.trade_date for row in self.rows if (not request.start or row.trade_date >= request.start)
                     and (not request.end or row.trade_date <= request.end))

    def get_dividend_events(self, request):
        self.record('events', request)
        return tuple(row for row in self.events if (not request.start or row.event_date >= request.start)
                     and (not request.end or row.event_date <= request.end))

    def get_daily_bars(self, request):
        self.record('bars', request)
        rows = tuple(row for row in self.rows if (not request.start or row.trade_date >= request.start)
                     and (not request.end or row.trade_date <= request.end))
        if request.count:
            rows = rows[-request.count:]
        return BatchResult(tuple(Success(code, DailyBarSeries(rows, request.adjustment)) for code in request.codes))

    def get_reports(self, request):
        self.record('reports', request)
        if self.report_failure:
            return BatchResult(tuple(Failure(code, ItemError('SOURCE_ERROR', 'failed')) for code in request.codes))
        field = 'm_timetag' if request.date_basis == 'report_time' else 'm_anntime'
        rows = tuple(row for row in self.balance if (not request.start or getattr(row, field) >= request.start)
                     and (not request.end or getattr(row, field) <= request.end))
        values = {name: (rows if name == 'Balance' else ()) if name in request.tables else None
                  for name in ('Balance', 'Income', 'CashFlow', 'Capital', 'PershareIndex')}
        return BatchResult(tuple(Success(code, FinancialReports(**values)) for code in request.codes))

    def providers(self):
        return Providers(self, self, self, self, self, self, self,
                         Capabilities({op: Capability(True, 'synthetic', None) for op in OPERATIONS}))


class AllModes(AdjustmentPolicy):
    """Synthetic policy accepts every mode while retaining the gugai exclusion."""
    def supports(self, events, mode):
        return all(event.source_gugai == 0 for event in events)


def make_storage_setup(tmp_path):
    source = Source()
    config = StorageConfig.from_config({}, tmp_path)
    repository = Repository(config.path, config.source_scope)
    now = [NOW]
    data = PersistentData(source.providers(), repository, config.policies, clock=lambda: now[0],
                          evidence=Proven(), adjustment=AdjustmentPolicy())
    return source, repository, data, now


@pytest.fixture
def setup(tmp_path):
    return make_storage_setup(tmp_path)
