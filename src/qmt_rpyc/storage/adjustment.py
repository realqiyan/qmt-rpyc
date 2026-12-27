"""Pure local price derivation. Adapter policy decides which cases are verified."""
from bisect import bisect_left, bisect_right
from dataclasses import replace
from datetime import date, datetime, time, timezone
import math

from qmt_rpyc.contracts.market import DailyBar
from qmt_rpyc.market_time import SHANGHAI

PRICE_FIELDS = ('open', 'high', 'low', 'close', 'previous_close')


class UnsupportedDerivation(ValueError):
    pass


class IncompleteCalendar(UnsupportedDerivation):
    """The source has actual bars outside the supplied session list."""


def _check_prices(o, h, l, c, pc, _isfinite=math.isfinite):
    if ((o is not None and not _isfinite(o))
            or (h is not None and not _isfinite(h))
            or (l is not None and not _isfinite(l))
            or (c is not None and not _isfinite(c))
            or (pc is not None and not _isfinite(pc))):
        raise UnsupportedDerivation('non-finite derived price')


def _build_bar(row, o, h, l, c, pc):
    _check_prices(o, h, l, c, pc)
    if type(row) is DailyBar:
        return DailyBar(
            row.trade_date, row.source_time, o, h, l, c, pc,
            row.volume, row.turnover, row.open_interest,
            row.source_suspension_flag, row.settlement_price,
        )
    return replace(row, open=o, high=h, low=l, close=c, previous_close=pc)


class AdjustmentPolicy:
    """Cash/bonus affine transforms and event-ratio products; no guessed gugai.

    Each mode was compared with the source's own output before being served locally.
    Front differs where a halt spans an ex-dividend date: the source answers such a
    window differently depending on where it starts, so no local formula matches both.
    The query service checks front's session completeness before using this
    formula; this additional check does not apply to front_ratio. Relevant
    gugai events stay on the source path. One policy serves every
    adapter, because they read the same QMT data.
    """
    VERIFIED_MODES = ('none', 'front', 'back', 'back_ratio', 'front_ratio')

    def supports(self, events, mode):
        """Formula support for already selected relevant events; no coverage check."""
        return mode in self.VERIFIED_MODES and all(event.source_gugai == 0 for event in events)

    def derive(self, rows, events, mode):
        if mode == 'none':
            return tuple(rows)
        if not rows:
            return ()
        is_front = mode.startswith('front')
        boundary = min(row.trade_date for row in rows) if is_front else max(row.trade_date for row in rows)
        relevant_events = tuple(event for event in events if
            (event.event_date > boundary if is_front else event.event_date <= boundary))
        if not self.supports(relevant_events, mode):
            raise UnsupportedDerivation('adjustment has not been verified for this source')
        if not relevant_events:
            for row in rows:
                _check_prices(row.open, row.high, row.low, row.close, row.previous_close)
            return tuple(rows)
        ordered = sorted(relevant_events, key=lambda event: event.event_date)
        if not is_front:
            ordered.reverse()
        keys = []
        factors = []
        is_affine = mode in ('front', 'back')
        isfinite = math.isfinite
        for event in ordered:
            ratio = 1 + event.stock_bonus + event.stock_gift + event.allotment_quantity
            offset = event.allotment_price * event.allotment_quantity - event.interest
            dr = event.dr
            if ratio <= 0 or not isfinite(ratio) or not isfinite(offset) or dr <= 0 or not isfinite(dr):
                raise UnsupportedDerivation('invalid event factor')
            keys.append(event.event_date if is_front else -event.event_date.toordinal())
            factors.append((offset, ratio) if is_affine else dr)
        if mode not in ('front', 'back', 'front_ratio', 'back_ratio'):
            raise UnsupportedDerivation('unknown adjustment')
        factors = tuple(factors)
        n_events = len(factors)
        result = []
        append = result.append
        prev_idx = -1
        cur = ()
        if mode == 'front':
            for row in rows:
                idx = bisect_right(keys, row.trade_date)
                if idx == n_events:
                    _check_prices(row.open, row.high, row.low, row.close, row.previous_close)
                    append(row)
                    continue
                if idx != prev_idx:
                    prev_idx = idx
                    cur = factors[idx:]
                o, h, l, c, pc = row.open, row.high, row.low, row.close, row.previous_close
                if o is not None and h is not None and l is not None and c is not None and pc is not None:
                    for offset, ratio in cur:
                        o = (o + offset) / ratio
                        h = (h + offset) / ratio
                        l = (l + offset) / ratio
                        c = (c + offset) / ratio
                        pc = (pc + offset) / ratio
                else:
                    for offset, ratio in cur:
                        if o is not None:
                            o = (o + offset) / ratio
                        if h is not None:
                            h = (h + offset) / ratio
                        if l is not None:
                            l = (l + offset) / ratio
                        if c is not None:
                            c = (c + offset) / ratio
                        if pc is not None:
                            pc = (pc + offset) / ratio
                append(_build_bar(row, o, h, l, c, pc))
        elif mode == 'back':
            for row in rows:
                idx = bisect_left(keys, -row.trade_date.toordinal())
                if idx == n_events:
                    _check_prices(row.open, row.high, row.low, row.close, row.previous_close)
                    append(row)
                    continue
                if idx != prev_idx:
                    prev_idx = idx
                    cur = factors[idx:]
                o, h, l, c, pc = row.open, row.high, row.low, row.close, row.previous_close
                if o is not None and h is not None and l is not None and c is not None and pc is not None:
                    for offset, ratio in cur:
                        o = o * ratio - offset
                        h = h * ratio - offset
                        l = l * ratio - offset
                        c = c * ratio - offset
                        pc = pc * ratio - offset
                else:
                    for offset, ratio in cur:
                        if o is not None:
                            o = o * ratio - offset
                        if h is not None:
                            h = h * ratio - offset
                        if l is not None:
                            l = l * ratio - offset
                        if c is not None:
                            c = c * ratio - offset
                        if pc is not None:
                            pc = pc * ratio - offset
                append(_build_bar(row, o, h, l, c, pc))
        elif mode == 'front_ratio':
            for row in rows:
                idx = bisect_right(keys, row.trade_date)
                if idx == n_events:
                    _check_prices(row.open, row.high, row.low, row.close, row.previous_close)
                    append(row)
                    continue
                if idx != prev_idx:
                    prev_idx = idx
                    cur = factors[idx:]
                o, h, l, c, pc = row.open, row.high, row.low, row.close, row.previous_close
                if o is not None and h is not None and l is not None and c is not None and pc is not None:
                    for dr in cur:
                        o = o / dr
                        h = h / dr
                        l = l / dr
                        c = c / dr
                        pc = pc / dr
                else:
                    for dr in cur:
                        if o is not None:
                            o = o / dr
                        if h is not None:
                            h = h / dr
                        if l is not None:
                            l = l / dr
                        if c is not None:
                            c = c / dr
                        if pc is not None:
                            pc = pc / dr
                append(_build_bar(row, o, h, l, c, pc))
        else:  # back_ratio
            for row in rows:
                idx = bisect_left(keys, -row.trade_date.toordinal())
                if idx == n_events:
                    _check_prices(row.open, row.high, row.low, row.close, row.previous_close)
                    append(row)
                    continue
                if idx != prev_idx:
                    prev_idx = idx
                    cur = factors[idx:]
                o, h, l, c, pc = row.open, row.high, row.low, row.close, row.previous_close
                if o is not None and h is not None and l is not None and c is not None and pc is not None:
                    for dr in cur:
                        o = o * dr
                        h = h * dr
                        l = l * dr
                        c = c * dr
                        pc = pc * dr
                else:
                    for dr in cur:
                        if o is not None:
                            o = o * dr
                        if h is not None:
                            h = h * dr
                        if l is not None:
                            l = l * dr
                        if c is not None:
                            c = c * dr
                        if pc is not None:
                            pc = pc * dr
                append(_build_bar(row, o, h, l, c, pc))
        return tuple(result)


class FillPolicy:
    """The source's own filling rule, for sessions inside the window that have no bar.

    The fabricated row repeats the previous close as its whole range, with no volume,
    turnover, previous close or settlement price, the previous open interest, the
    suspension flag set and the session's Shanghai midnight as its timestamp.
    Adjustment runs first so an ex-dividend date inside a halt stays continuous.
    A window whose first session has no bar keeps the source path instead.
    """
    def derive(self, rows, sessions, fill):
        if not fill:
            return tuple(rows)
        known = {row.trade_date: row for row in rows}
        # BigQMT can return a shorter calendar than its actual daily history.
        # Filling may insert missing sessions, but must never remove a bar.
        if not known.keys() <= set(sessions):
            raise IncompleteCalendar('calendar omits actual daily bars')
        result, previous = [], None
        for day in sessions:
            row = known.get(day)
            if row is None:
                if previous is None:
                    raise UnsupportedDerivation('a window beginning without a bar is not filled locally')
                row = replace(previous, trade_date=day, source_time=midnight(day), previous_close=0.0,
                              open=previous.close, high=previous.close, low=previous.close,
                              volume=0, turnover=0.0, source_suspension_flag=1, settlement_price=0.0)
            previous = row
            result.append(row)
        return tuple(result)


def midnight(day):
    """The Shanghai midnight a daily bar carries as its source time, in UTC."""
    if day == date.min:
        raise ValueError('Shanghai midnight for date.min precedes UTC range')
    return datetime.combine(day, time.min, SHANGHAI).astimezone(timezone.utc)
