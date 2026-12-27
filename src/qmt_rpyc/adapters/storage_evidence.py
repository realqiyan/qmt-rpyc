"""Conservative reusable-range evidence for QMT provider results.

The source calendar is authoritative only for an explicitly bounded past query. Bars
are reusable only with one actual bar for every source session. Missing sessions may
be suspensions or data not downloaded yet; they remain unknown. Financial
completeness has no deployed attestation and remains observed; BigQMT's explicit
event collection has its own evidence rule below.
"""
from dataclasses import dataclass
import logging

from qmt_rpyc.contracts.market import TradingDatesRequest
from qmt_rpyc.market_time import market_day, utc_now

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Evidence:
    reusable: bool
    reason: str


class ConservativeEvidence:
    """Default for sources without a verified completeness signal.

    Concrete records prove their own existence, not the absence of other records.
    A complete trading calendar plus an actual bar for EVERY expected session
    is sufficient for unfilled bars. Missing/suspended sessions stay unknown.
    Source-specific proofs can be injected without changing repositories.
    """
    reads_all_dividends = False
    supports_daily_segments = False

    def market_for(self, code):
        return None

    def assess(self, dataset, request, rows, start, end, calendar=None):
        return Evidence(False, 'source does not attest interval coverage')


class QmtCoverage(ConservativeEvidence):
    def __init__(self, market, clock=utc_now):
        self.market, self.clock = market, clock

    def market_for(self, code):
        # Explicit exchange identities, not suffix rewriting (SHO/SZO are not SH/SZ).
        market = code.rsplit('.',1)[-1]
        return market if market in ('SH','SZ') else None

    def sessions(self, market, start, end, calendar):
        """Sessions of a closed window, from the bridge when it offers its stored one."""
        if calendar is not None:
            return tuple(calendar())
        return tuple(self.market.get_trading_dates(TradingDatesRequest(market,start,end)))

    def assess(self, dataset, request, rows, start, end, calendar=None):
        today = market_day(self.clock())
        bounded = request.start is not None and request.end is not None and getattr(request,'count',None) is None
        if not bounded or end >= today:
            return Evidence(False, 'open, counted, or unfinished interval')
        if dataset == 'trading_dates':
            valid = bool(rows) and tuple(rows) == tuple(sorted(set(rows))) and all(start <= d <= end for d in rows)
            return Evidence(valid, 'bounded historical source calendar' if valid else 'empty or invalid calendar')
        if dataset == 'daily_bars':
            if request.adjustment != 'none' or request.fill_data:
                return Evidence(False, 'only actual unadjusted bars may establish coverage')
            market = self.market_for(request.codes[0])
            if market is None:
                return Evidence(False, 'unverified market identity')
            try:
                sessions = self.sessions(market,start,end,calendar)
            except Exception:
                logger.warning('Cannot obtain calendar evidence for bars', exc_info=True)
                return Evidence(False, 'calendar evidence unavailable')
            dates = tuple(row.trade_date for row in rows)
            valid = (bool(rows) and bool(sessions) and tuple(sessions) == tuple(sorted(set(sessions)))
                     and all(start <= day <= end for day in sessions)
                     and dates == tuple(sessions))
            return Evidence(valid, 'one actual bar per source session' if valid else 'missing or invalid session bars')
        return super().assess(dataset, request, rows, start, end, calendar)


class BigQmtCoverage(QmtCoverage):
    # ReferenceAdapter validates the entire per-security collection before
    # applying any requested date filters.
    reads_all_dividends = True
    # Raw, unfilled daily reads use independent per-session records. This
    # does not extend to a source's adjusted or suspension-filled results.
    supports_daily_segments = True

    def assess(self, dataset, request, rows, start, end, calendar=None):
        if dataset == 'dividend_events':
            # Only closed historical intervals (end < today) may claim permanent
            # reusable coverage; open or current-day queries must recheck daily.
            today = market_day(self.clock())
            valid = (start <= end < today
                     and len({row.source_event_at for row in rows}) == len(rows)
                     and all(start <= row.event_date <= end for row in rows))
            return Evidence(valid, 'validated full source event collection, filtered locally' if valid
                            else 'open, unfinished, or invalid source event collection')
        return super().assess(dataset, request, rows, start, end, calendar)
