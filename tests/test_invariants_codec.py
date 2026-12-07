"""Formal invariant proofs for strict codec roundtrip, PEP 604 unions, and rejections."""
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
import sys
from types import MappingProxyType
from typing import List, Literal, Optional, Tuple

import pytest

from qmt_rpyc.contracts.common import (
    BatchResult,
    CachedCodesRequest,
    CodesRequest,
    EmptyRequest,
    Failure,
    ItemError,
    OperationError,
    RefreshRequest,
    Success,
)
from qmt_rpyc.contracts.downloads import (
    DownloadProgress,
    DownloadStatus,
    FinancialDownloadRequest,
    HistoryDownloadRequest,
    TaskRef,
    TaskRequest,
)
from qmt_rpyc.contracts.errors import ProtocolError
from qmt_rpyc.contracts.financials import (
    BalanceRecord,
    CapitalRecord,
    CashFlowRecord,
    FinancialQuery,
    FinancialReports,
    IncomeRecord,
    PershareIndexRecord,
)
from qmt_rpyc.contracts.instruments import (
    DatePlaceholder,
    Instrument,
    KnownDate,
    TradingReference,
)
from qmt_rpyc.contracts.market import (
    DailyBar,
    DailyBarSeries,
    DailyBarsQuery,
    MarketTicks,
    MarketTicksRequest,
    Tick,
    TradingDatesRequest,
)
from qmt_rpyc.contracts.operations import CONTRACT_HASH, CONTRACT_VERSION, OPERATIONS
from qmt_rpyc.contracts.options import (
    ExpiryDates,
    ExpiryDatesRequest,
    OptionChain,
    OptionChainRequest,
    OptionContract,
)
from qmt_rpyc.contracts.reference import (
    DividendEvent,
    DividendQuery,
    IndexWeights,
    IndexWeightsRequest,
)
from qmt_rpyc.contracts.system import Capabilities, Capability, DownloadStats, Health, PersistentDataHealth
from qmt_rpyc.contracts.trading import (
    AccountRequest,
    Asset,
    ByExchangeOrderId,
    ByOrderId,
    CancelRequest,
    Order,
    OrderRequest,
    OrdersRequest,
    Position,
    Rejected,
    RequestRejected,
    RequestSucceeded,
    Submitted,
)
from qmt_rpyc.transport import codec

BASE_DAY = date(2026, 9, 21)
NOW = datetime(2026, 9, 29, 1, 0, 0, tzinfo=timezone.utc)


def _bar(day, close=10.0, **overrides):
    base = DailyBar(
        trade_date=day,
        source_time=datetime(day.year, day.month, day.day, 0, 0, tzinfo=timezone.utc),
        open=close - 0.1,
        high=close + 0.2,
        low=close - 0.3,
        close=close,
        previous_close=close - 0.05,
        volume=1000,
        turnover=10000.0,
        open_interest=0,
        source_suspension_flag=0,
        settlement_price=0.0,
    )
    return replace(base, **overrides) if overrides else base



# ---------------------------------------------------------------------------
# 4. Strict codec invariants proof
# ---------------------------------------------------------------------------


def _all_24_operation_samples():
    d1, d2 = BASE_DAY, BASE_DAY + timedelta(days=4)
    err = ItemError('NOT_FOUND', 'missing')
    op_err = OperationError(
        'SOURCE_ERROR', 'failed', 'market.get_ticks', CONTRACT_VERSION, 'sdk_execution', 'not_applicable', 'req-1'
    )
    inst = Instrument(
        'SH', '600000', 'Bank', DatePlaceholder('0'), KnownDate(d1), DatePlaceholder('0'), 100.0, 200.0, 100, None
    )
    tref = TradingReference(True, 10.0, None, 11.0, 9.0, 0.01)
    opt = OptionContract('510050.SH', 'ETF Call', 'CALL', d2, 2.5, 10000)
    tick = Tick(NOW, 10.0, 9.9, 10.2, 9.8, 9.95, 10000.0, 0.0, 0.0, 1000, 100, 1, 0, (10.1,), (9.9,), (10,), (20,))
    bar_series = DailyBarSeries((_bar(d1), _bar(d2)), 'none')
    div_ev = DividendEvent(d1, NOW, 1.1, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0)
    fin = FinancialReports(
        Balance=(BalanceRecord(d1, d2, 1.0, 2.0, 3.0, 4.0, 5.0),),
        Income=(IncomeRecord(d1, d2, 1.0, 2.0, 3.0, 0.5, 0.4),),
        CashFlow=(CashFlowRecord(d1, d2, 1.0, 2.0, 3.0, 4.0),),
        Capital=(CapitalRecord(d1, d2, 1.0, 2.0, 3.0, 4.0),),
        PershareIndex=(PershareIndexRecord(d1, d2, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0),),
    )
    order = Order(
        'acc1', '600000.SH', 'ord-1', 'ex-1', NOW, 'BUY', 'LIMIT', 10.0, 100, 100, 10.0, 'FILLED', 56, 'ok', 'ref1'
    )
    health = Health(
        True, True, NOW, 0, 0, 0, 12.5, 'connected', None, None, 1,
        DownloadStats(2, 0, 0, 1, 1), '0.10.0', 1, CONTRACT_VERSION,
        PersistentDataHealth(True, False, None, 0, 0),
    )
    return {
        'instruments.list_option_underlyings': (RefreshRequest(True), ('510050.SH',)),
        'instruments.get_details': (
            CachedCodesRequest(('600000.SH', 'BAD.SH'), refresh=False),
            BatchResult((Success('600000.SH', inst), Failure('BAD.SH', err))),
        ),
        'instruments.get_trading_reference': (
            CodesRequest(('600000.SH',)),
            BatchResult((Success('600000.SH', tref),)),
        ),
        'options.get_expiry_dates': (
            ExpiryDatesRequest('510050.SH', refresh=False),
            ExpiryDates(d1, (d1, d2)),
        ),
        'options.get_option_chain': (
            OptionChainRequest('510050.SH', d2),
            OptionChain(d1, ('10000001.SHO', '10000002.SHO')),
        ),
        'options.get_contract_details': (
            CachedCodesRequest(('10000001.SHO',)),
            BatchResult((Success('10000001.SHO', opt),)),
        ),
        'market.get_ticks': (
            CodesRequest(('600000.SH',)),
            BatchResult((Success('600000.SH', tick),)),
        ),
        'market.get_market_ticks': (
            MarketTicksRequest(('SH', 'SZ')),
            MarketTicks((Success('000001.SZ', tick), Failure('600000.SH', err))),
        ),
        'market.get_daily_bars': (
            DailyBarsQuery(('600000.SH',), d1, d2, adjustment='front', fill_data=False, event_cutoff=d2),
            BatchResult((Success('600000.SH', bar_series),)),
        ),
        'market.get_trading_dates': (
            TradingDatesRequest('SH', d1, d2),
            (d1, d2),
        ),
        'reference.get_dividend_events': (
            DividendQuery('600000.SH', d1, d2),
            (div_ev,),
        ),
        'reference.get_index_weights': (
            IndexWeightsRequest('000300.SH'),
            IndexWeights(MappingProxyType({'600000.SH': 0.05})),
        ),
        'financials.get_reports': (
            FinancialQuery(('600000.SH',), ('Balance', 'Income', 'CashFlow', 'Capital', 'PershareIndex'), d1, d2),
            BatchResult((Success('600000.SH', fin),)),
        ),
        'downloads.start_history': (
            HistoryDownloadRequest('600000.SH', '1d', d1, d2),
            TaskRef('task-1', 'HISTORY'),
        ),
        'downloads.start_financials': (
            FinancialDownloadRequest(('600000.SH',), ('Balance',), d1, d2),
            TaskRef('task-2', 'FINANCIAL'),
        ),
        'downloads.start_index_weights': (
            EmptyRequest(),
            TaskRef('task-3', 'INDEX_WEIGHTS'),
        ),
        'downloads.get_task': (
            TaskRequest('task-1'),
            DownloadStatus('task-1', 'HISTORY', 'failed', NOW, NOW, DownloadProgress(1, 0, '600000.SH', 'err'), op_err),
        ),
        'trading.get_asset': (
            AccountRequest('acc1'),
            Asset('acc1', 1000.0, 0.0, 5000.0, 6000.0),
        ),
        'trading.list_positions': (
            AccountRequest('acc1'),
            (Position('acc1', '600000.SH', 100, 100, 10.0, 1000.0),),
        ),
        'trading.list_orders': (
            OrdersRequest('acc1', cancelable_only=True),
            (order,),
        ),
        'trading.submit_order': (
            OrderRequest('acc1', '600000.SH', 'BUY', 100, 'LIMIT', 10.0, 'ref1'),
            Submitted('ord-1'),
        ),
        'trading.cancel_order': (
            CancelRequest('acc1', ByOrderId('ord-1')),
            RequestSucceeded(),
        ),
        'system.get_health': (
            EmptyRequest(),
            health,
        ),
        'system.get_capabilities': (
            EmptyRequest(),
            Capabilities(MappingProxyType({'system.get_health': Capability(True, 'bigqmt', None)})),
        ),
    }


def test_codec_roundtrip_all_24_contract_operations_and_hash_immutability():
    assert len(OPERATIONS) == 24
    assert CONTRACT_HASH == '0412c8f30bbd8b35931f5e07a67adbd1f0ce309fdef30c57577d4bc9935abf18'

    samples = _all_24_operation_samples()
    assert set(samples.keys()) == set(OPERATIONS.keys())

    for name, op in OPERATIONS.items():
        req, resp = samples[name]
        req_decoded = codec.decode(op.request_type, codec.loads(codec.dumps(req)))
        assert req_decoded == req
        assert codec.validate(op.request_type, req) == req

        resp_decoded = codec.decode(op.response_type, codec.loads(codec.dumps(resp)))
        assert resp_decoded == resp
        assert codec.validate(op.response_type, resp) == resp

    # Also verify alternate union variants not hit by primary sample
    alt_cancel_req = CancelRequest('acc1', ByExchangeOrderId('SH', 'ex-99'))
    assert codec.decode(CancelRequest, codec.loads(codec.dumps(alt_cancel_req))) == alt_cancel_req
    assert codec.decode(OPERATIONS['trading.submit_order'].response_type, {'status': 'rejected', 'reason': 'no cash'}) == Rejected('no cash')
    assert codec.decode(OPERATIONS['trading.cancel_order'].response_type, {'status': 'rejected', 'reason': 'done'}) == RequestRejected('done')
    assert codec.decode(OPERATIONS['trading.get_asset'].response_type, None) is None


def test_codec_pep604_default_factory_and_strict_rejections():
    # PEP 604 union syntax (X | Y) on Python 3.10+
    if sys.version_info >= (3, 10):
        union_int_str = int | str
        assert codec.decode(union_int_str, 7) == 7
        assert codec.decode(union_int_str, 'ok') == 'ok'
        assert codec.validate(union_int_str, 7) == 7
        assert codec.validate(union_int_str, 'ok') == 'ok'
        with pytest.raises(ProtocolError):
            codec.decode(union_int_str, True)

        opt_float = float | None
        assert codec.decode(opt_float, None) is None
        assert codec.decode(opt_float, 3) == 3.0
        assert codec.validate(opt_float, 3) == 3.0
        with pytest.raises(ProtocolError):
            codec.decode(opt_float, float('nan'))

        none_first = None | int
        assert codec.decode(none_first, None) is None
        assert codec.decode(none_first, 42) == 42

        disc_union = KnownDate | DatePlaceholder
        assert codec.decode(disc_union, {'kind': 'known', 'value': '2026-09-21'}) == KnownDate(BASE_DAY)
        assert codec.validate(disc_union, DatePlaceholder('0')) == DatePlaceholder('0')

    # default_factory support (creates fresh instances; status/kind still required)
    @dataclass(frozen=True)
    class WithFactories:
        req: int
        tags: Tuple[str, ...] = field(default_factory=tuple)
        items: List[int] = field(default_factory=list)

    a = codec.decode(WithFactories, {'req': 1})
    b = codec.decode(WithFactories, {'req': 1})
    assert a == WithFactories(1, (), [])
    assert a.items is not b.items

    @dataclass(frozen=True)
    class DiscWithFactory:
        value: int
        kind: Literal['only'] = field(default_factory=lambda: 'only')

    with pytest.raises(ProtocolError, match='missing DiscWithFactory.kind'):
        codec.decode(DiscWithFactory, {'value': 1})

    # Unicode digits fail at regex boundary (re.ASCII)
    for bad_date in ('２０２６-０９-２１', '٢٠٢٦-٠٩-٢١'):
        with pytest.raises(ProtocolError, match='expected YYYY-MM-DD date'):
            codec.decode(date, bad_date)
    for bad_ts in ('２０２６-０９-２１T００:００:００.００００００Z', '٢٠٢٦-٠٩-٢١T٠٠:٠٠:٠٠.٠٠٠٠٠٠Z'):
        with pytest.raises(ProtocolError, match='expected UTC instant'):
            codec.decode(datetime, bad_ts)

    # Bool rejected for int/float, NaN/Inf rejected, duplicate keys rejected, unknown fields rejected, naive datetime rejected
    for bad_num in (True, False):
        for t in (int, float, Optional[int], Optional[float]):
            with pytest.raises(ProtocolError):
                codec.decode(t, bad_num)
            with pytest.raises(ProtocolError):
                codec.validate(t, bad_num)

    for bad_float in (float('nan'), float('inf'), float('-inf')):
        with pytest.raises(ProtocolError):
            codec.encode(bad_float)
        with pytest.raises(ProtocolError):
            codec.decode(float, bad_float)
        with pytest.raises(ProtocolError):
            codec.validate(float, bad_float)

    for bad_json in ('{"k":1,"k":2}', '{"k":NaN}', '{"k":Infinity}', '{"k":1e309}'):
        with pytest.raises(ProtocolError):
            codec.loads(bad_json)

    with pytest.raises(ProtocolError, match='unknown fields'):
        codec.decode(RefreshRequest, {'refresh': False, 'extra': 1})

    naive = datetime(2026, 9, 21, 0, 0, 0)
    with pytest.raises(ProtocolError, match='naive datetime'):
        codec.encode(naive)
    with pytest.raises(ProtocolError, match='naive datetime'):
        codec.validate(datetime, naive)


