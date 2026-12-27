"""Opt-in, per-listener cache counters. Never retain request data or errors."""
from collections import Counter
from contextlib import contextmanager
from threading import Lock
from time import perf_counter_ns


_DATASETS = (
    'daily_bars', 'trading_dates', 'dividend_events', 'financials',
    'instruments', 'option_contracts', 'option_expiry_dates', 'option_underlyings',
)
_OUTCOMES = {'hit': 'hits', 'partial_hit': 'partial_hits', 'miss': 'misses'}
_SOURCE_REASONS = {
    'missing', 'expired', 'coverage', 'refresh', 'live', 'fallback', 'read_error', 'unverified',
}


class CacheStats:
    def __init__(self):
        self._lock = Lock()
        self._counts = {name: Counter() for name in _DATASETS}
        self._reasons = {name: Counter() for name in _DATASETS}

    def lookup(self, dataset, outcome):
        with self._lock:
            self._counts[dataset][_OUTCOMES[outcome]] += 1

    def duplicates(self, dataset, count):
        with self._lock:
            self._counts[dataset]['duplicate_rows'] += count

    def request(self, dataset):
        """Time one outer provider call, including its dependencies and lock waits."""
        return self._timed(dataset)

    def source(self, dataset, reason):
        """Time one read-through attempt, including failures."""
        if reason not in _SOURCE_REASONS:
            raise ValueError('unknown cache source reason')
        return self._timed(dataset, reason)

    @contextmanager
    def _timed(self, dataset, reason=None):
        started = perf_counter_ns()
        try:
            yield
        finally:
            elapsed = perf_counter_ns() - started
            with self._lock:
                counts = self._counts[dataset]
                if reason is None:
                    counts['requests'] += 1
                    counts['request_ns'] += elapsed
                else:
                    counts['source_ns'] += elapsed
                    self._reasons[dataset][reason] += 1

    def snapshot(self, repository):
        with self._lock:
            datasets = {}
            for name, counts in self._counts.items():
                reasons = self._reasons[name]
                lookups = counts['hits'] + counts['partial_hits'] + counts['misses']
                datasets[name] = dict(
                    requests=counts['requests'], request_time_ms=counts['request_ns'] / 1_000_000,
                    hits=counts['hits'], partial_hits=counts['partial_hits'], misses=counts['misses'],
                    hit_rate=counts['hits'] / lookups if lookups else None,
                    source_calls=sum(reasons.values()), source_reasons=dict(reasons),
                    source_time_ms=counts['source_ns'] / 1_000_000, duplicate_rows=counts['duplicate_rows'],
                )
        return dict(datasets=datasets, sqlite=repository.statistics())


class BarRead:
    """Temporary evidence for one security. Only totals leave the request."""
    def __init__(self, stats):
        self.stats = stats
        self.fetched = False
        self.known = {}
        self.known_before_read = False
        self.used_history = False

    def cached(self, rows):
        self.known = {row.trade_date: row for row in rows}
        self.known_before_read = bool(self.known)

    def received(self, query, rows):
        if query.adjustment == 'none' and not query.fill_data:
            count = sum(self.known.get(row.trade_date) == row for row in rows)
            if count:
                self.stats.duplicates('daily_bars', count)
            self.known.update((row.trade_date, row) for row in rows)

    def finish(self, result):
        if result is None:
            outcome = 'miss'
        elif not self.fetched:
            outcome = 'hit'
        elif self.used_history:
            outcome = 'partial_hit'
        else:
            outcome = 'miss'
        self.stats.lookup('daily_bars', outcome)
