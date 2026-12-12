"""BigQMT STOCK trading with explicit identity reconciliation and no replay."""
import logging
import math
import time
import uuid
from datetime import datetime
from dataclasses import asdict

from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.contracts.trading import Asset, Position, Order, Submitted, Rejected, RequestSucceeded, RequestRejected
from qmt_rpyc.market_time import SHANGHAI
from .conversions import number

logger = logging.getLogger(__name__)

STATUSES = {48: 'UNREPORTED', 49: 'WAIT_REPORTING', 50: 'REPORTED', 51: 'CANCEL_PENDING',
            52: 'PARTIAL_CANCEL_PENDING', 53: 'PARTIAL_CANCELLED', 54: 'CANCELLED',
            55: 'PARTIALLY_FILLED', 56: 'FILLED', 57: 'REJECTED'}

_MIN_RECONCILE_READ_TIMEOUT = 0.5


def unknown(message):
    return ProviderError('SOURCE_ERROR', '', message, 'sdk_execution', 'unknown')


def _parse_order_timestamp(insert_date, insert_time):
    date_part = str(insert_date or '').strip()
    time_part = str(insert_time or '').strip()
    if len(date_part) == 8 and date_part.isdigit():
        if not time_part or time_part == '0':
            time_part = '000000'
        elif time_part.isdigit() and len(time_part) < 6:
            time_part = time_part.zfill(6)
    return datetime.strptime(date_part + time_part, '%Y%m%d%H%M%S').replace(tzinfo=SHANGHAI)


class TradingAdapter:
    def __init__(self, transport, observation_seconds=10, clock=time.monotonic, sleep=time.sleep):
        self.transport, self.observation_seconds = transport, observation_seconds
        self.clock, self.sleep = clock, sleep

    def _call(self, command, args, timeout=None):
        result = self.transport.request(command, args, timeout=timeout)
        if not isinstance(result, dict) or type(result.get('ok')) is not bool:
            raise ValueError('invalid trading envelope')
        if not result['ok']:
            outcome = result.get('outcome')
            if outcome not in ('unknown', 'not_executed'):
                raise unknown('invalid trading error outcome')
            error = result.get('error')
            category = 'API_UNAVAILABLE' if error == 'API_UNAVAILABLE' else 'SOURCE_ERROR'
            message = ('BigQMT trading API unavailable' if category == 'API_UNAVAILABLE'
                       else 'BigQMT trading command failed: ' + str(error))
            raise ProviderError(category, '', message,
                                'sdk_execution' if outcome == 'unknown' else 'pre_execution', outcome)
        return result['data']

    def _read(self, account, kind, cancelable=False, timeout=None):
        value = self._call('trade_read', dict(account=account, kind=kind, cancelable_only=cancelable), timeout=timeout)
        for row in value['rows']:
            if row['m_strAccountID'] != account:
                raise ValueError('trade account mismatch')
        return value['account_type'], value['rows']

    def get_asset(self, r):
        kind, rows = self._read(r.account, 'ACCOUNT')
        if not rows:
            return None
        if len(rows) != 1:
            raise ValueError('ambiguous asset identity')
        row = rows[0]
        return Asset(r.account, number(row['m_dAvailable']), number(row['m_dFrozenCash']),
                     number(row['m_dStockValue']), number(row['m_dBalance']))

    def list_positions(self, r):
        kind, rows = self._read(r.account, 'POSITION')
        result = [Position(r.account, row['m_strInstrumentID'] + '.' + row['m_strExchangeID'],
                           row['m_nVolume'], row['m_nCanUseVolume'],
                           number(row['m_dOpenPrice']), number(row['m_dMarketValue'])) for row in rows]
        if len({p.instrument for p in result}) != len(result):
            raise ValueError('duplicate position identity')
        return tuple(sorted(result, key=lambda p: p.instrument))

    def list_orders(self, r):
        kind, rows = self._read(r.account, 'ORDER', r.cancelable_only)
        by_ref = {}
        for row in rows:
            order = Order(account=r.account,
                instrument=row['m_strInstrumentID'] + '.' + row['m_strExchangeID'],
                order_id=row['m_strOrderRef'], exchange_order_id=row['m_strOrderSysID'] or None,
                submitted_at=_parse_order_timestamp(row['m_strInsertDate'], row['m_strInsertTime']),
                side={23: 'BUY', 24: 'SELL'}.get(row['m_nOpType'], 'UNKNOWN'),
                pricing='UNKNOWN',
                submitted_price=number(row['m_dLimitPrice']), requested_quantity=row['m_nVolumeTotalOriginal'],
                filled_quantity=row['m_nVolumeTraded'], average_fill_price=number(row['m_dTradedPrice']),
                status=STATUSES.get(row['m_nOrderStatus'], 'UNKNOWN'), source_status=row['m_nOrderStatus'],
                source_status_message=row['m_strErrorMsg'], correlation_ref=row['m_strRemark'])
            existing = by_ref.get(order.order_id)
            if existing is not None:
                # Some deployments emit both a local signal row (no sysid) and a broker row
                # with the same m_strOrderRef; keep the broker row and reject true duplicates.
                if existing.exchange_order_id is None and order.exchange_order_id is not None:
                    by_ref[order.order_id] = order
                elif existing.exchange_order_id is not None and order.exchange_order_id is None:
                    continue
                else:
                    raise ValueError('duplicate order reference')
            else:
                by_ref[order.order_id] = order
        return tuple(sorted(by_ref.values(), key=lambda o: (o.submitted_at, o.order_id)))

    def submit_order(self, r):
        marker = r.correlation_ref or 'qp' + uuid.uuid4().hex[:20]
        args = dict(account=r.account, instrument=r.instrument, side=r.side, quantity=r.quantity,
                    pricing=r.pricing, price=r.price if r.price is not None else 0,
                    strategy_name='', marker=marker)
        value = self._call('trade_submit', args)
        # Reconciliation runs outside QMT's callback: timers and heartbeats can progress.
        try:
            before = {ref for ref in value['before_refs'] if ref}
            deadline = self.clock() + self.observation_seconds
            while self.clock() < deadline:
                remaining = deadline - self.clock()
                read_timeout = max(_MIN_RECONCILE_READ_TIMEOUT, min(self.transport.timeout, remaining))
                try:
                    _, rows = self._read(r.account, 'ORDER', timeout=read_timeout)
                except ProviderError as exc:
                    if exc.outcome != 'unknown' and exc.category in ('SOURCE_ERROR', 'NOT_CONNECTED'):
                        logger.warning('Transient read error while reconciling order (marker=%s): %s', marker, exc)
                        self.sleep(.2)
                        continue
                    raise
                matches = [row for row in rows if row['m_strRemark'] == marker]
                for row in matches:
                    if (row['m_strOrderRef'] in before
                            or row['m_strInstrumentID'] + '.' + row['m_strExchangeID'] != r.instrument
                            or row['m_nVolumeTotalOriginal'] != r.quantity
                            or (row['m_nOpType'] in (23, 24) and row['m_nOpType'] != (23 if r.side == 'BUY' else 24))
                            or (r.pricing == 'LIMIT' and not math.isclose(row['m_dLimitPrice'], r.price, rel_tol=0.0, abs_tol=1e-6))):
                        raise ValueError('submission correlation mismatch')
                broker = [row for row in matches if row['m_strOrderSysID']]
                if len(broker) > 1:
                    raise ValueError('ambiguous broker submission correlation')
                # The deployment produces a local signal row and a broker row
                # for one remark. Only the uniquely identified broker row can
                # establish an accepted order. Preserve source rows in queries.
                selected = broker[0] if broker else matches[0] if len(matches) == 1 and matches[0]['m_nOrderStatus'] == 57 else None
                if selected is not None:
                    if selected['m_nOrderStatus'] == 57:
                        return Rejected(selected['m_strErrorMsg'] or 'broker rejected order')
                    ref = selected['m_strOrderRef']
                    if not isinstance(ref, str) or not ref:
                        raise ValueError('missing submission reference')
                    return Submitted(ref)
                self.sleep(.2)
        except Exception as exc:
            logger.warning('Order submission reconciliation failed (marker=%s)', marker, exc_info=True)
            raise unknown('submission reconciliation failed (marker=%s); inspect orders; do not retry' % marker) from exc
        logger.warning('Order submission not observed before deadline (marker=%s)', marker)
        raise unknown('submission not observed before deadline (marker=%s); inspect orders; do not retry' % marker)

    def cancel_order(self, r):
        value = self._call('trade_cancel', dict(account=r.account, target=asdict(r.target)))
        if type(value['accepted']) is not bool or type(value['source_code']) is not int:
            raise unknown('unrecognized cancellation response; do not retry')
        if value['accepted']:
            return RequestSucceeded()
        logger.warning('Native cancellation not accepted: source_code=%s', value['source_code'])
        return RequestRejected('cancellation request not accepted')
