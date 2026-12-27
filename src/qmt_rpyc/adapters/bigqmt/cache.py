"""Bounded successful-discovery cache with single-flight refresh per key."""
from collections import OrderedDict
from concurrent.futures import Future
import threading
import time


class DiscoveryCache:
    def __init__(self, ttl=300, capacity=32, clock=time.monotonic):
        if ttl <= 0 or type(capacity) is not int or capacity < 1:
            raise ValueError('cache bounds must be positive')
        self.ttl, self.capacity, self.clock = ttl, capacity, clock
        self.lock = threading.Lock()
        self.values, self.pending = OrderedDict(), {}
        self.hits = self.misses = 0

    def get(self, key, load, *, refresh=False, warm=False):
        with self.lock:
            now = self.clock()
            for old_key, (expires, _) in list(self.values.items()):
                if expires <= now:
                    del self.values[old_key]
            previous = self.values.get(key)
            if previous is not None and not refresh:
                self.hits += 1
                self.values.move_to_end(key)
                return previous[1]
            flight = self.pending.get(key)
            # A forced read can join another forced read, but must not wait
            # for an older ordinary lookup to publish stale candidates.
            leader = flight is None or (refresh and not flight[1])
            if leader:
                publish = not refresh or warm or previous is not None or flight is not None
                # Bound new keys, but always coalesce refreshes of keys that
                # already have a slot. Otherwise two successful refreshes can
                # publish out of order when unrelated reads fill the queue.
                tracked = previous is not None or flight is not None or len(self.pending) < self.capacity
                flight = (Future(), refresh)
                if tracked:
                    self.pending[key] = flight
                self.misses += 1
        future, _ = flight
        if not leader:
            return future.result()
        try:
            value = load()
            with self.lock:
                # clear() and newer refreshes detach older loads from this key.
                if publish and self.pending.get(key) is flight:
                    self.values[key] = self.clock() + self.ttl, value
                    self.values.move_to_end(key)
                    while len(self.values) > self.capacity:
                        self.values.popitem(last=False)
            future.set_result(value)
            return value
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            if tracked:
                with self.lock:
                    if self.pending.get(key) is flight:
                        del self.pending[key]

    def clear(self):
        with self.lock:
            self.pending.clear()
            self.values.clear()

    def discard_matching(self, select_keys):
        """Select and invalidate related entries atomically, including pending loads."""
        with self.lock:
            groups = {key: value for key, (_, value) in self.values.items()}
            for key in self.pending:
                groups.setdefault(key, ())
            for key in select_keys(groups):
                self.pending.pop(key, None)
                self.values.pop(key, None)

    def info(self):
        with self.lock:
            return dict(ttl_seconds=self.ttl, capacity=self.capacity, entries=len(self.values),
                        refreshing=len(self.pending), hits=self.hits, misses=self.misses)
