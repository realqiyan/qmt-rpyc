"""Read-through application service over typed providers and business repositories."""
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import cached_property, partial
from itertools import groupby
import logging
import math
from typing import Callable, Optional

from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.adapters.interfaces import OptionCandidate, SupportsContractLookup
from qmt_rpyc.adapters.storage_evidence import ConservativeEvidence
from qmt_rpyc.contracts.common import BatchResult, CachedCodesRequest, Failure, ItemError, Success
from qmt_rpyc.contracts.financials import FINANCIAL_TABLES, FinancialReports
from qmt_rpyc.contracts.instruments import KnownDate
from qmt_rpyc.contracts.market import DailyBarSeries, TradingDatesRequest
from qmt_rpyc.contracts.options import ExpiryDates
from qmt_rpyc.contracts.reference import DividendQuery
from qmt_rpyc.contracts.operations import OPERATIONS
from qmt_rpyc.contracts.validation import validate_result
from qmt_rpyc.market_time import market_day, utc_now
from qmt_rpyc.transport import codec

from .adjustment import AdjustmentPolicy, FillPolicy, IncompleteCalendar, UnsupportedDerivation
from .concurrency import PartitionLocks
from .coverage import gaps, covered, covered_rows
from .repository import Partition, Write
from .stats import BarRead

logger = logging.getLogger(__name__)
FULL_START, FULL_END = date.min, date.max
DAY = timedelta(days=1)
# An unset daily-bar beginning is a window of this length, anchored at the request end.
DAYS_PER_YEAR = 365
# Bound the extra calendar probe. An inconclusive week always falls back
# to the native filled series, regardless of weekdays or holiday patterns.
PREFIX_PROBE = timedelta(weeks=1)


@dataclass(frozen=True)
class QueryTime:
    """One acquisition boundary shared by cache checks and dependency writes."""
    started: datetime

    @property
    def today(self):
        return market_day(self.started)


@dataclass(frozen=True)
class BarQuery(QueryTime):
    """Per-security acquisition time and a calendar reader shared by this batch."""
    read_sessions: Callable[[TradingDatesRequest, QueryTime], Optional[tuple]]
    trace: Optional[BarRead] = None


@dataclass(frozen=True)
class History:
    """Verified rows for the closed part of a request, and what backs them."""
    start: date
    rows: tuple
    writes: tuple
    complete: bool
    unproven: tuple = ()


class PersistentData:
    def __init__(self, source, repository, policies, workers=8, clock=utc_now,
                 evidence=None, adjustment=None, fill=None, stats=None):
        self.source, self.repository, self.policies = source, repository, policies
        self.workers, self.clock = workers, clock
        self.evidence = evidence or ConservativeEvidence()
        self.adjustment = adjustment or AdjustmentPolicy()
        self.fill = fill or FillPolicy()
        self.locks = PartitionLocks()
        self._today_sessions = {}
        self.stats = stats

    def _lookup(self, dataset, outcome):
        if self.stats is not None:
            self.stats.lookup(dataset, outcome)

    def _source(self, dataset, reason):
        return self.stats.source(dataset, reason) if self.stats is not None else nullcontext()

    @staticmethod
    def _miss_reason(cached):
        if cached is None:
            return 'read_error'
        if cached.expired:
            return 'expired'
        return 'coverage' if cached.rows or cached.coverage else 'missing'

    def call(self, operation, method, request):
        capability = self.source.capabilities.operations[operation]
        if not capability.available:
            raise ProviderError('API_UNAVAILABLE', operation, capability.reason)
        result = codec.validate(OPERATIONS[operation].response_type, method(request))
        validate_result(operation, request, result)
        return result

    def batch(self, request, one):
        if not request.codes:
            return BatchResult(())
        def run(code):
            try:
                with self.locks.hold(('security', code)):
                    value = one(code)
                    return value if isinstance(value, Failure) else Success(code, value)
            except ProviderError:
                logger.warning('Persistent query source failure for one item', exc_info=True)
                return Failure(code, ItemError('SOURCE_ERROR', 'source unavailable for requested data'))
            except (ValueError, TypeError, KeyError, codec.ProtocolError):
                logger.warning('Persistent query result validation failed', exc_info=True)
                return Failure(code, ItemError('INVALID_RESULT', 'source result does not satisfy the contract'))
            except Exception:
                logger.exception('Persistent query failed for one item')
                return Failure(code, ItemError('SOURCE_ERROR', 'source item failed'))
        if len(request.codes) == 1:
            return BatchResult((run(request.codes[0]),))
        with ThreadPoolExecutor(max_workers=min(self.workers, len(request.codes))) as pool:
            return BatchResult(tuple(pool.map(run, request.codes)))

    def read(self, partition, start, end, category, state='', state_category=None, context=None, count=None):
        return self.repository.read(partition, start, end, self.policies[category],
                                    context.started if context else self.clock(),
                                    state, self.policies[state_category] if state_category else None, count)

    def snapshot(self, partition, category, refresh, load, unpack, pack, *, stored_by_loader=False):
        with self.locks.hold((partition.dataset, partition.entity)):
            reason = 'refresh'
            if not refresh:
                cached = self.read(partition, FULL_START, FULL_END, category, 'complete')
                reason = self._miss_reason(cached)
                if cached is not None and cached.state_updated is not None:
                    try:
                        result = pack(cached.rows)
                    except (ValueError, IndexError):
                        reason = 'unverified'
                        logger.warning("Cached collection no longer satisfies its query semantics", exc_info=True)
                    else:
                        self._lookup(category, 'hit')
                        return result
            # Start time is conservative if a source call crosses midnight.
            started = self.clock()
            self._lookup(category, 'miss')
            with self._source(category, reason):
                value = load()
            if isinstance(value, Failure) or stored_by_loader:
                return value
            rows = tuple(unpack(value))
            self.repository.write((Write(partition, rows, FULL_START, FULL_END, True, started, 'complete'),))
            return value

    @contextmanager
    def _detail_locks(self, codes):
        # Discovery and direct detail requests take the same locks in the same order.
        with ExitStack() as stack:
            for code in sorted(codes):
                stack.enter_context(self.locks.hold(('security', code)))
            yield

    def _cached_details(self, dataset, codes, refresh):
        if refresh or not codes:
            return {}, 'refresh'
        snapshots = self.repository.read_many(
            dataset, codes, '', FULL_START, FULL_END, self.policies[dataset], self.clock(), 'complete')
        if snapshots is None:
            return {}, 'read_error'
        values = {}
        reason = 'missing'
        for code, cached in snapshots.items():
            if cached.state_updated is not None and len(cached.rows) == 1:
                values[code] = cached.rows[0]
            elif cached.expired:
                reason = 'expired'
            elif reason == 'missing':
                reason = self._miss_reason(cached)
        return values, reason

    def _detail_lookup(self, dataset, cached, missing):
        if cached or missing:
            self._lookup(dataset, 'hit' if not missing else 'partial_hit' if cached else 'miss')

    @staticmethod
    def _detail_write(dataset, code, value, started):
        return Write(Partition(dataset, code), (value,), FULL_START, FULL_END, True, started, 'complete')

    def details(self, request, contracts=False):
        dataset = 'option_contracts' if contracts else 'instruments'
        operation = 'options.get_contract_details' if contracts else 'instruments.get_details'
        method = self.source.options.get_contract_details if contracts else self.source.instruments.get_details
        if not request.codes:
            return BatchResult(())
        with self._detail_locks(request.codes):
            cached, reason = self._cached_details(dataset, request.codes, request.refresh)
            results = {code: Success(code, value) for code, value in cached.items()}
            missing = tuple(code for code in request.codes if code not in cached)
            self._detail_lookup(dataset, cached, missing)
            if missing:
                started = self.clock()
                query = replace(request, codes=missing, refresh=True)
                try:
                    with self._source(dataset, reason):
                        loaded = self.call(operation, method, query)
                except (ValueError, TypeError, KeyError, codec.ProtocolError):
                    logger.warning('Persistent batch source validation failed',exc_info=True)
                    loaded = BatchResult(tuple(Failure(code,ItemError('INVALID_RESULT','source result failed validation'))
                                               for code in missing))
                except Exception:
                    logger.exception('Persistent batch source unavailable')
                    loaded = BatchResult(tuple(Failure(code,ItemError('SOURCE_ERROR','source unavailable for requested data'))
                                               for code in missing))
                writes = []
                for item in loaded.items:
                    results[item.code] = item
                    if isinstance(item,Success):
                        writes.append(self._detail_write(dataset, item.code, item.value, started))
                if contracts and isinstance(self.source.options, SupportsContractLookup):
                    observed = {item.code: (item.value.underlying, item.value.expiry_date)
                                for item in loaded.items if isinstance(item, Success)}
                    writes.extend(self._changed_expiries(observed, started, request.refresh))
                self.repository.write(writes)
            return BatchResult(tuple(results[code] for code in request.codes))

    def _changed_expiries(self, observed, started, refresh, replacing=None):
        # Individual contracts can disprove a previous grouping. Only a fresh
        # membership list can establish the complete replacement.
        if not observed:
            return []
        affected = set()
        if refresh:
            previous, _ = self._cached_details('option_contracts', tuple(observed), refresh=False)
            for code, (owner, expiry) in observed.items():
                old = previous.get(code)
                if old is None:
                    affected.add(owner)
                elif (old.underlying, old.expiry_date) != (owner, expiry):
                    affected.update((old.underlying, owner))
        affected = self.source.options.invalidate_discovery(affected, observed, replacing)
        return [Write(Partition('option_expiry_dates', code), (), FULL_START, FULL_END, False, started)
                for code in affected]

    @cached_property
    def option_source(self):
        options = self.source.options
        if isinstance(options, SupportsContractLookup):
            return options.with_contract_lookup(self._option_candidates)
        return options

    def _option_candidates(self, underlying, today, codes, refresh, load):
        # Only the source list establishes membership. A cached contract can
        # supply terms for that code, never add a code to the current chain.
        with self._detail_locks(codes):
            started = self.clock()
            if market_day(started) != today:
                raise ProviderError('SOURCE_ERROR', '', 'market day changed during option discovery')
            cached, reason = self._cached_details('option_contracts', codes, refresh)
            by_code = {code: OptionCandidate(code, value.expiry_date, value)
                       for code, value in cached.items() if value.underlying == underlying}
            missing = tuple(code for code in codes if code not in by_code)
            self._detail_lookup('option_contracts', by_code, missing)
            if len(by_code) != len(cached):
                reason = 'unverified'
            # An empty load still checks the bridge instance after the SQLite
            # read and lock wait. It does not make a native request.
            with self._source('option_contracts', reason) if missing else nullcontext():
                loaded = load(missing)
            if tuple(item.code for item in loaded) != missing:
                raise ValueError('incomplete option discovery')
            by_code.update((item.code, item) for item in loaded)
            observed = {item.code: (underlying, item.expiry) for item in loaded}
            writes = self._changed_expiries(observed, started, refresh, replacing=underlying)
            for item in loaded:
                if item.contract is not None:
                    writes.append(self._detail_write('option_contracts', item.code, item.contract, started))
                elif refresh or item.code in cached:
                    # A valid new expiry must not be undone by older terms
                    # when the refreshed row lacks e.g. its contract unit.
                    writes.append(Write(Partition('option_contracts', item.code), (), FULL_START,
                                        FULL_END, False, started))
            dates = tuple(sorted({item.expiry for item in by_code.values() if item.expiry >= today}))
            writes.append(Write(Partition('option_expiry_dates', underlying), dates, FULL_START, FULL_END,
                                True, started, 'complete'))
            self.repository.write(writes)
            return tuple(by_code[code] for code in codes)

    def option_chain(self, request):
        # Chain discovery also replaces the complete expiry snapshot. Serialize
        # with expiry reads before entering discovery or taking security locks.
        with self.locks.hold(('option_expiry_dates', request.underlying)):
            return self.option_source.get_option_chain(request)

    def underlyings(self, request):
        return self.snapshot(Partition('option_underlyings', ''), 'option_underlyings', request.refresh,
            lambda: self.call('instruments.list_option_underlyings', self.source.instruments.list_option_underlyings,
                              replace(request, refresh=True)), tuple, tuple)

    def expiry_dates(self, request):
        today = market_day(self.clock())
        def pack(rows):
            return ExpiryDates(today, rows)
        return self.snapshot(Partition('option_expiry_dates', request.underlying), 'option_expiry_dates', request.refresh,
            lambda: self.call('options.get_expiry_dates', self.option_source.get_expiry_dates, request),
            lambda result: result.dates, pack,
            stored_by_loader=isinstance(self.source.options, SupportsContractLookup))

    def bounds(self, request, context=None):
        today = (context or QueryTime(self.clock())).today
        start = request.start or FULL_START
        if request.end is not None:
            end = request.end
        elif isinstance(request, DividendQuery):
            end = FULL_END
        else:
            end = max(today, request.start) if request.start is not None else today
        return start, end

    @staticmethod
    def proven_end(coverage):
        """Last day the cache proves, or None when it proves nothing at all."""
        return max((hi for _, hi in coverage), default=None)

    def live_split(self, start, end, today, proven):
        """Boundary between what the cache proves and what must be read again.

        Only the current Shanghai day is still open, so everything the cache
        proves is history and the remainder is read from the source once. A
        boundary the cache does not reach leaves nothing to splice, and the
        caller keeps the exact original request instead.
        """
        if end != today:
            return end, None
        history_end = min(end - DAY, proven) if proven is not None else None
        if history_end is None or history_end < start:
            return None, None
        return history_end, history_end + DAY

    def calendar(self, request, start, end, context: BarQuery):
        market = self.evidence.market_for(request.codes[0])
        if market is None or start > end:
            return None
        query = TradingDatesRequest(market, start, end, refresh=request.refresh)
        return context.read_sessions(query, context)

    def _load_sessions(self, query, context):
        try:
            return self.trading_dates(query, context)
        except (ProviderError, ValueError, TypeError, KeyError, codec.ProtocolError):
            # Evidence that cannot get the calendar simply proves nothing; the
            # caller still answers from the source.
            logger.warning('Cannot reuse the stored calendar as bar evidence', exc_info=True)
            return None
        except Exception:
            logger.exception('Unexpected failure while reading the stored calendar')
            return None

    def range_read(self, partition, request, category, load, row_date, *, state='', state_category=None,
                   context=None, window=None, calendar_tail=None):
        """Return rows and staged write; callers can atomically publish dependencies."""
        context = context or QueryTime(self.clock())
        start, end = self.bounds(request, context)
        # An event lookup may be narrower than the complete source collection.
        # A closed window still uses historical coverage after the daily check expires.
        lo, hi = window or (start, end)
        check = state if hi >= context.today else ''
        # SQLite can never satisfy a calendar window that includes today.
        reason = 'refresh' if request.refresh else 'live'
        if not request.refresh and (category != 'trading_dates' or hi < context.today):
            count = getattr(request, 'count', None)
            cached = self.read(partition, lo, hi, category, check, state_category, context, count)
            if cached is not None:
                if count is not None:
                    hit = len(cached.rows) == count
                else:
                    hit = cached.state_updated is not None if check else not gaps(lo, hi, cached.coverage)
                if hit:
                    self._lookup(category, 'partial_hit' if calendar_tail == 'live' else 'hit')
                    return tuple(row for row in cached.rows if lo <= row_date(row) <= hi), None
            reason = self._miss_reason(cached)
        # A split calendar has one lookup. Its tail may either complete a miss
        # from memory or require a separate source call after a history hit.
        self._lookup(category, 'partial_hit' if calendar_tail == 'cached' else 'miss')
        with self._source(category, reason):
            rows = tuple(load())
        if any(not start <= row_date(row) <= end for row in rows):
            raise ValueError('source result outside query interval')
        if category == 'trading_dates':
            return rows, self.historical_write(partition, request, rows, start, end, context, row_date)
        if partition.dataset == 'dividend_events' and end >= context.today:
            historical_end = context.today - DAY
            if start > historical_end:
                return rows, None
            closed = tuple(row for row in rows if row_date(row) <= historical_end)
            closed_request = replace(request, end=historical_end)
            proof = self.evidence.assess(partition.dataset, closed_request, closed, start, historical_end)
            return rows, Write(partition, rows, start, end, proof.reusable, context.started, state,
                               coverage_end=historical_end, preserve_coverage=not request.refresh)
        proof = self.evidence.assess(partition.dataset, request, rows, start, end)
        return rows, Write(partition, rows, start, end, proof.reusable, context.started, state,
                           preserve_coverage=not request.refresh)

    def historical_write(self, partition, request, rows, start, end, context, row_date, calendar=None):
        """Only days closed when acquisition began may enter historical storage."""
        end = min(end, context.today - DAY)
        if start > end:
            return None
        closed = tuple(row for row in rows if row_date(row) <= end)
        query = replace(request, end=end) if request.end is not None else request
        if partition.dataset == 'daily_bars' and calendar is None:
            calendar = partial(self.calendar, query, start, end, context)
        proof = self.evidence.assess(partition.dataset, query, closed, start, end, calendar)
        if not proof.reusable and (start == FULL_START or getattr(request, 'count', None) is not None or not closed):
            return None
        return Write(partition, closed, start, end, proof.reusable, context.started,
                     preserve_coverage=not request.refresh)

    def trading_dates(self, request, context=None):
        with self.locks.hold(('calendar', request.market)):
            context = context or QueryTime(self.clock())
            today = context.today
            if (request.end and request.end > today) or (request.start and request.start > today):
                raise ProviderError('INVALID_ARGUMENTS', 'market.get_trading_dates', 'future calendar coverage is not verified')
            start, end = self.bounds(request, context)
            if end != today:
                return self._closed_dates(request, context)

            observed, session = self._today_sessions.get(request.market, (None, None))
            if (not request.refresh and session == today
                    and self.policies['trading_dates'].valid(observed, context.started)):
                if start == today or request.count == 1:
                    self._lookup('trading_dates', 'hit')
                    return (today,)
                if request.start is not None:
                    return self._closed_dates(replace(request, end=today - DAY), context, tail='cached') + (today,)
                if request.count is not None:
                    suffix = self._counted_dates(request, context)
                    if suffix is not None:
                        self._lookup('trading_dates', 'hit')
                        return suffix

            rows = self._through_today(request, context)
            # A delayed bar request may have started before a newer calendar
            # read. Keep the timestamp of a retraction but never serve it as a hit.
            if observed is None or observed <= context.started:
                session = today if rows and rows[-1] == today else None
                self._today_sessions[request.market] = context.started, session
            return rows

    def _counted_dates(self, request, context):
        """Only a continuously covered suffix can supply the days before today."""
        needed = request.count - 1
        cached = self.read(Partition('trading_dates', request.market), FULL_START, context.today - DAY,
                           'trading_dates', context=context, count=needed)
        if cached is None or len(cached.rows) < needed:
            return None
        return cached.rows + (context.today,)

    def _through_today(self, request, context):
        """Read at least today's session from the source, preserving open and counted windows."""
        today = context.today
        if request.refresh or request.start is None or request.start == today:
            return self._closed_dates(request, context)
        partition = Partition('trading_dates', request.market)
        cached = self.read(partition, request.start, today - DAY, 'trading_dates', context=context)
        history_end, tail_start = self.live_split(
            request.start, today, today, self.proven_end(cached.coverage) if cached else None)
        if history_end is None:
            return self._closed_dates(request, context)
        rows = self._closed_dates(replace(request, end=history_end), context, tail='live')
        tail, writes = self._tail_dates(request, partition, tail_start, today, context)
        self.repository.write(writes)
        return rows + tail

    def _closed_dates(self, request, context, tail=None):
        if request.end is None:
            request = replace(request, end=context.today)
        rows, write = self.range_read(Partition('trading_dates', request.market), request, 'trading_dates',
            lambda: self.call('market.get_trading_dates', self.source.market.get_trading_dates, request),
            lambda day: day, context=context, calendar_tail=tail)
        self.repository.write((write,) if write else ())
        return rows

    def _tail_dates(self, request, partition, start, end, context):
        """The unproven calendar remainder; only its closed days are persisted."""
        query = replace(request, start=start, end=end, count=None)
        with self._source('trading_dates', 'live'):
            rows = self.call('market.get_trading_dates', self.source.market.get_trading_dates, query)
        if any(not start <= day <= end for day in rows):
            raise ValueError('source result outside query interval')
        closed = tuple(day for day in rows if day < context.today)
        if not closed:
            return rows, ()
        closed_end = max(closed)
        write = self.historical_write(partition, query, closed, start, closed_end, context, lambda day: day)
        if write is None or not write.reusable:
            return rows, ()
        return rows, (write,)

    def dividends(self, request):
        with self.locks.hold(('security', request.code)):
            rows, write = self._dividend_rows(request, QueryTime(self.clock()))
            self.repository.write((write,) if write else ())
            return rows

    def _dividend_rows(self, request, context):
        """Only an unfiltered collection can attest the event set for adjustment."""
        query = DividendQuery(request.code, refresh=request.refresh) if self.evidence.reads_all_dividends else request
        start, end = self.bounds(request, context)
        unbounded = query.start is None and query.end is None
        state, category = ('adjustment', 'adjustment_events') if unbounded else ('', None)
        rows, write = self.range_read(Partition('dividend_events', query.code), query, 'dividend_events',
            lambda: self.call('reference.get_dividend_events', self.source.reference.get_dividend_events, query),
            lambda row: row.event_date, state=state, state_category=category, context=context, window=(start, end))
        if query != request:
            rows = tuple(row for row in rows if start <= row.event_date <= end)
        return rows, write

    def financials(self, request):
        def one(code):
            query = replace(request, codes=(code,))
            start, end = self.bounds(query)
            values = {table: None for table in FINANCIAL_TABLES}
            reason = 'refresh'
            if not request.refresh:
                for table in request.tables:
                    cached = self.read(Partition(table, code, request.date_basis), start, end, 'financials')
                    if cached is None or gaps(start, end, cached.coverage):
                        reason = self._miss_reason(cached)
                        break
                    values[table] = cached.rows
                else:
                    self._lookup('financials', 'hit')
                    return FinancialReports(**values)
            # A single missing table reloads the security's entire requested set.
            self._lookup('financials', 'miss')
            started = self.clock()
            with self._source('financials', reason):
                item = self.call('financials.get_reports', self.source.financials.get_reports, query).items[0]
            if isinstance(item, Failure):
                return item
            writes = []
            for table in request.tables:
                rows = getattr(item.value, table)
                field = 'm_timetag' if request.date_basis == 'report_time' else 'm_anntime'
                if any(not start <= getattr(row,field) <= end for row in rows):
                    raise ValueError('financial source returned records outside query')
                proof = self.evidence.assess(table, query, rows, start, end)
                writes.append(Write(Partition(table,code,request.date_basis), rows,start,end,
                                    proof.reusable,started,invalidate_financial=True))
            self.repository.write(writes)
            return item.value
        return self.batch(request, one)

    def daily_bars(self, request):
        """Answer one security at a time against its own proven cache boundary."""
        # A counted request has no beginning to resolve, so it needs no listing date.
        listed = self.listing_dates(request.codes) if request.count is None else {}
        # Ordinary reads recheck coverage and freshness at each security's
        # acquisition time. Only explicit refreshes share a fresh source read.
        calendars = {}

        def sessions(query, context):
            if not query.refresh:
                return self._load_sessions(query, context)
            key = query, context.today
            with self.locks.hold(('calendar', query.market)):
                if key not in calendars:
                    dates = self._load_sessions(query, context)
                    if dates is None:
                        return None
                    calendars[key] = dates
                return calendars[key]

        def one(code):
            trace = BarRead(self.stats) if self.stats is not None else None
            context = BarQuery(self.clock(), sessions, trace)
            query = self.normalized(replace(request, codes=(code,)), code, context.today, listed)
            result = None
            try:
                result = self._daily(query, context)
                return result
            finally:
                if trace is not None:
                    trace.finish(result if isinstance(result, DailyBarSeries) else None)
        return self.batch(request, one)

    def listing_dates(self, codes):
        """Listing dates the source reports, for the beginning clamp. Absent means the
        requested beginning is kept rather than guessed."""
        return {item.code: item.value.listed_date.value
                for item in self.details(CachedCodesRequest(tuple(codes))).items
                if isinstance(item, Success) and isinstance(item.value.listed_date, KnownDate)}

    def normalized(self, request, code, today, listed):
        """Resolve a daily-bar beginning into a window the bridge can verify.

        An unset beginning becomes one year before the request end, because an open
        beginning is never reusable. A beginning earlier than the reported listing date
        starts at the listing instead, where the source has no fabricated rows.
        """
        if request.count is not None:
            return replace(request, end=request.end or today)
        end = request.end or (max(today, request.start) if request.start is not None else today)
        start = request.start or end - timedelta(days=DAYS_PER_YEAR)
        first = listed.get(code)
        return replace(request, start=first if first is not None and start < first <= end else start, end=end)

    def _raw_writes(self, request, rows, context, calendar, allow_segments):
        today = context.today
        rows = tuple(row for row in rows if row.trade_date < today)
        start, end = self.bounds(request, context)
        if request.start is None and rows:
            # Prove only the returned suffix, never claim a historical beginning.
            start = rows[0].trade_date
        evidence_request = replace(request, start=start, end=end, count=None) if rows else request
        partition = Partition('daily_bars', request.codes[0])
        if not rows:
            return ()
        sessions = None
        if self.evidence.supports_daily_segments and allow_segments:
            closed_end = min(end, today - DAY)
            sessions = (calendar() if calendar else
                        self.calendar(evidence_request, start, closed_end, context))
            calendar = lambda: sessions or ()
        write = self.historical_write(partition, evidence_request, rows, start, end, context,
                                      lambda row: row.trade_date, calendar)
        if write is None:
            return ()
        if write.reusable or not sessions:
            return (write,)
        return self._verified_runs(write, sessions, evidence_request, context)

    def _verified_runs(self, write, sessions, request, context):
        """Split only internal gaps bracketed by actual source bars. A short
        calendar or a truncated price window cannot prove any such split.
        """
        by_day = {row.trade_date: row for row in write.rows}
        if (sessions[0] not in by_day or sessions[-1] not in by_day
                or not by_day.keys() <= set(sessions)):
            return (write,)
        # A refresh first revokes old coverage, including gaps, in this same
        # transaction. Ordinary reads never erase unobserved ranges.
        writes = [] if write.preserve_coverage else [replace(write, rows=())]
        # Only a verified preceding session can distinguish a leading holiday
        # from the beginning of the calendar. Never extrapolate the tail.
        first = write.start if self._verified_start(request, write.start, sessions, context) else sessions[0]
        for present, group in groupby(sessions, by_day.__contains__):
            if present:
                rows = tuple(by_day[day] for day in group)
                lo = first if rows[0].trade_date == sessions[0] else rows[0].trade_date
                writes.append(Write(write.partition, rows, lo, rows[-1].trade_date, True, write.updated))
        return tuple(writes)

    def derivable(self, request, events, start, end):
        """Whether the bridge can reproduce this request's own result locally.

        Check formula support for the supplied window, not data completeness.
        Closed count queries supply their actual suffix start after selecting rows.
        Front's session completeness and filling are checked in _derive.
        """
        return self.adjustment.supports(self.relevant_events(request, events, start, end), request.adjustment)

    def may_derive(self, request, events, start, end, event_proven):
        """Whether local derivation is allowed from the events read for this request.

        An explicit ``event_cutoff`` is the caller's opt-in: derive from the events
        read for this request even when the source does not attest reusable coverage,
        because the source's own adjustment reads the same data. Without a cutoff the
        bridge keeps requiring reusable event coverage. An event the formula cannot
        reproduce (a relevant gugai) still fails to derive in either case.
        """
        if not self.derivable(request, events, start, end):
            return False
        return request.event_cutoff is not None or event_proven

    def relevant_events(self, request, events, start, end):
        """Apply the cutoff, then select front events after start or back events through end.

        Front includes events after the query end to preserve the latest anchor.
        For a cached count suffix, start is its first selected bar's date.
        """
        events = self._cut_events(request, events)
        if request.adjustment.startswith('front'):
            return tuple(event for event in events if event.event_date > start)
        return tuple(event for event in events if event.event_date <= end)

    def _cut_events(self, request, events):
        """Drop events after an explicit cutoff so a historical request stays causal."""
        cutoff = request.event_cutoff
        if cutoff is None:
            return events
        return tuple(event for event in events if event.event_date <= cutoff)

    @staticmethod
    def _cutoff_failure(code):
        return Failure(code, ItemError(
            'SOURCE_ERROR', 'event_cutoff requires a locally derivable adjustment'))

    def _read_bars(self, query, context, reason):
        if context.trace is not None:
            context.trace.fetched = True
        with self._source('daily_bars', reason):
            item = self.call('market.get_daily_bars', self.source.market.get_daily_bars, query).items[0]
        if context.trace is not None and isinstance(item, Success):
            context.trace.received(query, item.value.rows)
        return item

    def _daily(self, request, context):
        """Verified history up to what the cache proves, then the unproven remainder."""
        code = request.codes[0]
        today = context.today
        start, end = self.bounds(request, context)
        events, event_writes, event_proven = self._adjustment_events(request, code, context)
        if end > today or (request.count is None and request.start is None):
            return self._source_daily(request, events, event_proven, event_writes, context)
        partition = Partition('daily_bars', code)
        # A live count needs the suffix at the latest proven boundary. The
        # remaining days, including today, are read from the source below.
        cache_end = None if request.count is not None and end == today else end
        cached = None if request.refresh else self.read(
            partition, start, cache_end, 'daily_bars', context=context, count=request.count)
        history_end, tail_start = self.live_split(
            start, end, today, self.proven_end(cached.coverage) if cached else None)
        has_history = cached is not None and any(lo <= end and hi >= start for lo, hi in cached.coverage)
        if history_end is None or not has_history:
            # A cold query already needs the full window. Do not read it twice
            # when the response turns out to have unprovable coverage.
            # Never promote an incomplete replacement over known good history.
            reason = 'refresh' if request.refresh else 'live' if end == today else self._miss_reason(cached)
            return self._source_daily(request, events, event_proven, event_writes, context,
                                      reason=reason, allow_segments=request.refresh or cached is not None)
        if context.trace is not None:
            context.trace.cached(covered_rows(cached.rows, cached.coverage, lambda row: row.trade_date))
        # Closed count queries resolve their actual suffix start in _history_bars;
        # _answer checks support against that boundary instead of date.min.
        if tail_start is not None and request.count is None and not self.derivable(request, events, start, end):
            # An adjustment this bridge cannot reproduce locally, so the still-open day
            # and the whole window keep the source's own factors in one call.
            return self._source_daily(request, events, event_proven, event_writes, context)
        tail, tail_writes = (), ()
        if tail_start is not None:
            tail, tail_writes = self._tail_bars(request, partition, tail_start, end, context)
            if isinstance(tail, Failure):
                return tail
            if request.count is not None:
                # The unproven remainder is read whole; a counted request keeps
                # only its newest bars before splicing the confirmed history.
                tail = tail[-request.count:]
        history = self._history_bars(request, partition, start, history_end, tail, cached, context)
        if isinstance(history, Failure):
            return history
        return self._answer(request, history, history_end, tail, tail_writes,
                            event_proven, events, event_writes, context)

    def _adjustment_events(self, request, code, context):
        """Event dependency rows, the write that carries them, and their verdict."""
        if request.adjustment == 'none':
            return (), (), True
        event_query = DividendQuery(code, refresh=request.refresh)
        events, event_write = self._dividend_rows(event_query, context)
        return events, ((event_write,) if event_write else ()), (event_write is None or event_write.reusable)

    def _history_bars(self, request, partition, start, end, tail, cached, context):
        """Closed-window rows from the given snapshot, with the writes that back them."""
        if request.count is not None:
            # The live tail already answers part of the count.
            needed = request.count - len(tail)
            if needed <= 0:
                return History(tail[0].trade_date, (), (), True)
            if len(cached.rows) < needed:
                return History(start, (), (), False)
            chosen = cached.rows[-needed:]
            return History(chosen[0].trade_date, chosen, (), True)
        missing = gaps(start, end, cached.coverage)
        # A range read may include observations in gaps or beyond history_end.
        window = (row for row in cached.rows if start <= row.trade_date <= end)
        if not missing:
            return History(start, tuple(window), (), True)
        rows = tuple(covered_rows(window, cached.coverage, lambda row: row.trade_date))
        if (self.evidence.supports_daily_segments and rows
                and (len(missing) == 1 or (missing[0][0] > rows[0].trade_date
                                          and missing[-1][1] < rows[-1].trade_date))):
            return self._complete_segments(request, partition, start, end, rows, missing, context)
        merged = {row.trade_date: row for row in rows}
        staged = []
        for lo,hi in missing:
            query = replace(request, start=lo, end=hi, count=None, adjustment='none', fill_data=False,
                            event_cutoff=None)
            item = self._read_bars(query, context, 'coverage')
            if isinstance(item, Failure):
                return item
            raw = item.value.rows
            write = self.historical_write(partition, query, raw, lo, hi, context, lambda row: row.trade_date)
            if write is not None:
                staged.append(write)
            if write is None or not write.reusable:
                return History(start, rows, tuple(staged), False)
            merged.update((row.trade_date,row) for row in raw)
        return History(start, tuple(merged[day] for day in sorted(merged)), tuple(staged), True)

    def _verified_start(self, request, start, sessions, context):
        """The first visible session can be the limit of the native calendar.
        Require evidence of an earlier session before treating a prefix as closed.
        """
        if not sessions or sessions[0] <= start or not self.evidence.supports_daily_segments:
            return True
        market = self.evidence.market_for(request.codes[0])
        lo = max(start, FULL_START + PREFIX_PROBE) - PREFIX_PROBE
        hi = sessions[0] - DAY
        query = TradingDatesRequest(market, lo, hi, refresh=request.refresh)
        with self.locks.hold(('calendar', market)):
            if not request.refresh:
                cached = self.read(Partition('trading_dates', market), FULL_START, hi,
                                   'trading_dates', context=context, count=1)
                if cached and cached.rows:
                    return cached.rows[-1] < start
            previous = context.read_sessions(query, context)
            if request.refresh and previous == ():
                # This contradicts any old proof. Do not certify the empty
                # response or delete the old observed dates.
                self.repository.write((Write(Partition('trading_dates', market), (), lo, hi,
                                              False, context.started),))
            return bool(previous and previous[-1] < start)

    def _complete_segments(self, request, partition, start, end, rows, missing, context):
        """Probe the span of the gaps once. The calendar alone cannot exclude
        real prices, and an empty native slice alone cannot prove a holiday.
        """
        lo, hi = missing[0][0], missing[-1][1]
        query = replace(request, start=lo, end=hi, adjustment='none', fill_data=False, event_cutoff=None)
        item = self._read_bars(query, context, 'coverage')
        if isinstance(item, Failure):
            return item
        fresh = {row.trade_date: row for row in item.value.rows}
        # Several gaps can enclose already verified prices. A change to those
        # prices requires one coherent source view rather than a splice.
        if any(fresh.get(row.trade_date) != row for row in rows if lo <= row.trade_date <= hi):
            return History(start, rows, (), False)
        known = {row.trade_date: row for row in rows}
        known.update(fresh)
        sessions = self.calendar(request, start, end, context)
        if not sessions or not known.keys() <= set(sessions):
            return History(start, rows, (), False)
        if lo == start and not self._verified_start(request, start, sessions, context):
            return History(start, rows, (), False)
        # A calendar correction may have added a day inside an older segment.
        # Check the live evidence itself, even if SQLite could not save it.
        sampled = set(covered_rows(sessions, missing, lambda day: day))
        if set(sessions) - sampled != {row.trade_date for row in rows}:
            return History(start, rows, (), False)
        merged = tuple(known[day] for day in sessions if day in known)
        writes, unproven = [], []
        for left, right in missing:
            days = sessions[bisect_left(sessions, left):bisect_right(sessions, right)]
            if all(day in fresh for day in days):
                # Even an empty interval has been probed against both sources.
                # Do not renew the timestamps of the surrounding cached rows.
                writes.append(Write(partition, tuple(fresh[day] for day in days),
                                    left, right, True, context.started))
            else:
                unproven.append((left, right))
        # Only bounded internal gaps are safe to fill for this response.
        if unproven and hi >= rows[-1].trade_date:
            return History(start, rows, (), False)
        return History(start, merged, tuple(writes), True, tuple(unproven))

    def _tail_bars(self, request, partition, start, end, context):
        """The unproven remainder, read once; only its closed part is persisted."""
        query = replace(request, start=start, end=end, count=None, adjustment='none', fill_data=False,
                        event_cutoff=None)
        item = self._read_bars(query, context, 'live')
        if isinstance(item, Failure):
            return item, ()
        rows = item.value.rows
        if any(not start <= row.trade_date <= end for row in rows):
            raise ValueError('source result outside query interval')
        closed = tuple(row for row in rows if row.trade_date < context.today)
        if not closed:
            return rows, ()
        closed_end = max(row.trade_date for row in closed)
        write = self.historical_write(partition, query, closed, start, closed_end, context, lambda row: row.trade_date)
        if write is None or not write.reusable:
            return rows, ()
        return rows, (write,)

    def _needs_sessions(self, request, start, events):
        return request.fill_data or (request.adjustment == 'front' and bool(
            self.relevant_events(request, events, start, request.end)))

    def _history_changed(self, request, history, history_end, sessions, context):
        """Only verified history promised one real bar per session. Never apply
        this test to the live tail or to a freshly read suspension gap.
        """
        if history.start > history_end:
            return False
        if sessions is not None:
            changed = set(day for day in sessions if day <= history_end).symmetric_difference(
                row.trade_date for row in history.rows)
            return any(not covered(day, history.unproven) for day in changed)
        # An unfilled read does not need a live calendar. Compare only the
        # portion for which we have valid (possibly more recent) local evidence.
        market = self.evidence.market_for(request.codes[0])
        if market is None:
            return False
        calendar = self.read(Partition('trading_dates', market), history.start, history_end,
                             'trading_dates', context=context)
        if not calendar or not calendar.coverage:
            return False
        differences = set(calendar.rows).symmetric_difference(row.trade_date for row in history.rows)
        return any(covered(day, calendar.coverage) and not covered(day, history.unproven)
                   for day in differences)

    def _answer(self, request, history, history_end, tail, tail_writes, event_proven, events, event_writes, context):
        """Derive locally once every dependency is verified; otherwise ask the source."""
        code, start, end = request.codes[0], history.start, request.end
        writes = event_writes + tail_writes + history.writes
        if history.complete and self.may_derive(request, events, start, end, event_proven):
            sessions = self.calendar(request, start, end, context) if self._needs_sessions(request, start, events) else None
            if self._history_changed(request, history, history_end, sessions, context):
                return self._source_daily(request, events, event_proven, event_writes, context)
            try:
                result = self._derive(request, start, history.rows + tail, events, writes, sessions, context)
            except UnsupportedDerivation:
                if request.event_cutoff is not None:
                    return self._cutoff_failure(code)
                return self._source_answer(request, writes, context)
            if context.trace is not None:
                # A cached price can anchor a fill even if count later trims it.
                context.trace.used_history = bool(history.rows and context.trace.known_before_read)
            return result
        if (request.adjustment == 'front'
                and self.relevant_events(request, events, start, end)
                and any(write.partition.dataset == 'daily_bars' and not write.reusable for write in writes)):
            # A gap response already failed the coverage check. Reading the same
            # raw window again cannot prove front safe; keep the original query.
            if request.event_cutoff is not None:
                return self._cutoff_failure(code)
            return self._source_answer(request, writes, context)
        # Unknown filling/event cases use the exact original query; no partial concatenation.
        return self._source_daily(request, events, event_proven, writes, context)

    def _derive(self, request, start, rows, events, writes, sessions, context):
        if rows and request.adjustment == 'front' and self.relevant_events(request, events, start, request.end):
            # Native front can depend on the query beginning when events fall in a
            # gap between actual bars. Filled rows cannot prove that gap harmless.
            if sessions is None or tuple(row.trade_date for row in rows) != sessions:
                raise UnsupportedDerivation('front requires an actual bar for every source session')
        # The source fills after adjusting, so a halt crossing an ex-dividend date
        # keeps the adjusted series continuous; the same order is used here.
        adjusted = self.adjustment.derive(rows, self._cut_events(request, events), request.adjustment)
        if request.fill_data:
            try:
                if sessions is None:
                    raise IncompleteCalendar('calendar unavailable for fill_data')
                if rows and sessions and rows[0].trade_date == sessions[0] and not self._verified_start(
                        request, start, sessions, context):
                    raise IncompleteCalendar('no session precedes the requested window')
                # A fully suspended window can have neither a raw bar nor a
                # calendar entry, but QMT can still supply a filled row.
                if not rows and not sessions:
                    raise IncompleteCalendar('empty calendar and no actual bars')
                adjusted = self.fill.derive(adjusted, sessions, True)
            except IncompleteCalendar:
                if request.event_cutoff is None or self.evidence.market_for(request.codes[0]) is None:
                    raise
                dates = self._verified_fill_dates(request, start, rows, context)
                adjusted = self.fill.derive(adjusted, dates, True)
        if request.count is not None:
            # A counted request counts filled rows too, so the trim follows the filling.
            adjusted = adjusted[-request.count:]
        if request.adjustment != 'none':
            isfinite = math.isfinite
            for row in adjusted:
                for val in (row.open, row.high, row.low, row.close, row.previous_close):
                    if val is not None and not isfinite(val):
                        raise codec.ProtocolError('non-finite number')
        result = DailyBarSeries(adjusted, request.adjustment)
        self.repository.write(writes)
        return result

    def _verified_fill_dates(self, request, start, rows, context):
        """A cutoff rules out the source's latest adjustment. Verify the source's
        unadjusted fill against the actual bars before using just its dates.
        A counted query needs the real anchor even if filling trims it away.
        """
        query = replace(request, adjustment='none', event_cutoff=None)
        if rows and request.count is not None:
            query = replace(query, start=start, count=None)
        item = self._read_bars(query, context, 'fallback')
        if isinstance(item, Failure):
            raise UnsupportedDerivation('source cannot verify fill dates')
        dates = tuple(row.trade_date for row in item.value.rows)
        if self.fill.derive(rows, dates, True) != item.value.rows:
            raise UnsupportedDerivation('source fill disagrees with actual daily bars')
        return dates

    def _source_daily(self, request, events, event_proven, writes, context, *, reason='fallback', allow_segments=False):
        """Answer from the source.

        The unadjusted series is the only shape this bridge stores, so a request it can
        reproduce locally reads that series and derives the answer in memory;
        anything else keeps the exact original request. The source path is also the
        only one that may answer an open interval.
        """
        today = context.today
        raw_request = replace(request, adjustment='none', fill_data=False, event_cutoff=None)
        start, end = self.bounds(raw_request, context)
        # A future bound is never provable, so it keeps the source's own answer.
        deferred_count_front = (
            end <= today
            and request.count is not None
            and request.adjustment.startswith('front')
            and (request.event_cutoff is not None or event_proven)
        )
        derivable = end <= today and self.may_derive(request, events, start, end, event_proven)
        if request.event_cutoff is not None and not (derivable or deferred_count_front):
            return self._cutoff_failure(request.codes[0])
        if not (derivable or deferred_count_front or request.refresh):
            return self._source_answer(request, writes, context, reason)
        raw = self._read_bars(raw_request, context, reason)
        if isinstance(raw, Failure):
            return raw
        if not raw.value.rows and request.fill_data and request.event_cutoff is None:
            # Only the source can supply the price preceding a fully suspended
            # window. An empty raw window also establishes no reusable coverage.
            return self._source_answer(request, writes, context)
        if request.count is not None:
            # A counted read has no beginning of its own: its span is the rows it
            # returned, which is what event checks, filling, and the trim work over.
            start = raw.value.rows[0].trade_date if raw.value.rows else end
        if deferred_count_front:
            derivable = (not raw.value.rows and not request.fill_data) or self.may_derive(request, events, start, end, event_proven)
            if request.event_cutoff is not None and not derivable:
                return self._cutoff_failure(request.codes[0])
        sessions = calendar = None
        if derivable and self._needs_sessions(request, start, events):
            sessions = self.calendar(request, start, end, context)
            # Reuse the exact evidence consulted for filling. A failed read
            # proves no sessions and must not trigger a second calendar call.
            def calendar():
                return () if sessions is None else tuple(day for day in sessions if day < today)
        staged = writes + self._raw_writes(raw_request, raw.value.rows, context, calendar,
                                           allow_segments=allow_segments and request.adjustment != 'front')
        if derivable:
            try:
                return self._derive(request, start, raw.value.rows, events, staged, sessions, context)
            except UnsupportedDerivation:
                if request.event_cutoff is not None:
                    return self._cutoff_failure(request.codes[0])
        return self._source_answer(request, staged, context)

    def _source_answer(self, request, writes, context, reason='fallback'):
        """Whatever the source returns for the request as asked, with staged writes."""
        item = self._read_bars(request, context, reason)
        if isinstance(item, Failure):
            return item
        self.repository.write(writes)
        return item.value
