"""Correlated, bounded service transport; no automatic call replay."""
import math
import queue
import threading
import time
import uuid

from qmt_rpyc.adapters.errors import ProviderError
from .bridge_queue import BRIDGE_VERSION, MAX_WAIT_SECONDS, RESPONSE_LIMIT, wire_dump, wire_load
from .winpipe import DEFAULT_PIPE, MAX_CONNECTIONS, PipeClient, pipe_path


DEFAULT_REQUEST_TIMEOUT = 30


class BridgeCapacityError(ProviderError):
    def __init__(self):
        super().__init__('SOURCE_ERROR', '', 'BigQMT bridge capacity wait expired')


def _validate_timeout(value, upper=None):
    if type(value) not in (int, float):
        raise ValueError('bridge timeout must be a positive finite number')
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError('bridge timeout must be a positive finite number') from exc
    if not math.isfinite(numeric) or numeric <= 0:
        raise ValueError('bridge timeout must be a positive finite number')
    if upper is not None and numeric > upper:
        raise ValueError('bridge timeout is outside supported range')
    return value


class PipeTransport:
    def __init__(self, name=DEFAULT_PIPE, timeout=DEFAULT_REQUEST_TIMEOUT, exchange_fn=None):
        pipe_path(name)
        _validate_timeout(timeout, upper=MAX_WAIT_SECONDS)
        self.name, self.timeout = name, timeout
        # An injected exchange is the one-shot test seam; production reuses one
        # persistent connection per concurrent slot, so the strategy never
        # rebuilds a pipe instance between requests.
        self.exchange = exchange_fn
        # LIFO so a released connection is the next one reused; the None
        # placeholders only cover the initial concurrent slots.
        self.pool = queue.LifoQueue()
        for _ in range(MAX_CONNECTIONS):
            self.pool.put(None)
        self.instance = None
        self._invalidation_generation = 0
        self.lock = threading.Lock()
        self._on_invalidate = None
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS - 1)
        self.heartbeat_slots = threading.BoundedSemaphore(1)
        self.active_business = self.active_heartbeat = 0

    def set_on_invalidate(self, callback):
        with self.lock:
            self._on_invalidate = callback

    def diagnostics(self):
        with self.lock:
            return dict(instance=self.instance, business_capacity=MAX_CONNECTIONS - 1,
                        heartbeat_capacity=1, active_business=self.active_business,
                        active_heartbeat=self.active_heartbeat, timeout_seconds=self.timeout)

    def invalidate(self):
        with self.lock:
            observed = self.instance
        if observed is not None:
            self._invalidate(observed)

    def _invalidate(self, observed_instance):
        callback = None
        with self.lock:
            if self.instance == observed_instance and self.instance is not None:
                self.instance = None
                self._invalidation_generation += 1
                callback = self._on_invalidate
        if callback is not None:
            callback()

    def close_pool(self):
        """Close all pooled PipeClient handles and restore empty slot placeholders."""
        clients = []
        while True:
            try:
                clients.append(self.pool.get_nowait())
            except queue.Empty:
                break
        for client in clients:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        for _ in range(len(clients)):
            self.pool.put(None)

    def _acquire_client(self, deadline):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('bridge client wait deadline')
            try:
                client = self.pool.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError('bridge client wait deadline')
            if client is not None:
                return client
            try:
                return PipeClient(self.name)
            except Exception:
                self.pool.put(None)
                raise

    def request(self, operation, arguments, timeout=None):
        mutation = operation in ('trade_submit', 'trade_cancel')
        if timeout is not None:
            _validate_timeout(timeout)
        wait = self.timeout if timeout is None else min(timeout, self.timeout)
        deadline = time.monotonic() + wait
        with self.lock:
            instance = self.instance
            invalidation_gen = self._invalidation_generation
        if operation != 'ping' and instance is None:
            raise ProviderError('NOT_CONNECTED', '', 'BigQMT strategy bridge is not connected')
        heartbeat = operation == 'ping'
        slots = self.heartbeat_slots if heartbeat else self.slots
        if not slots.acquire(timeout=max(0, deadline - time.monotonic())):
            raise BridgeCapacityError()
        counter = 'active_heartbeat' if heartbeat else 'active_business'
        with self.lock:
            setattr(self, counter, getattr(self, counter) + 1)
        try:
            request_id = uuid.uuid4().hex
            request = dict(version=BRIDGE_VERSION, instance=None if operation == 'ping' else instance,
                id=request_id, operation=operation, arguments=dict(arguments),
                expires_at=time.time() + max(0, deadline - time.monotonic()))
            client = None
            try:
                wire = wire_dump(request)
                if self.exchange is not None:
                    raw = self.exchange(self.name, wire, deadline)
                else:
                    client = self._acquire_client(deadline)
                    raw = client.exchange(wire, deadline)
                reply = wire_load(raw, RESPONSE_LIMIT)
                expected = {'version', 'instance', 'id', 'error' if 'error' in reply else 'result'}
                if (type(reply) is not dict or set(reply) != expected or type(reply['version']) is not int
                        or reply['id'] != request_id
                        or type(reply['instance']) is not str or len(reply['instance']) != 32
                        or any(char not in '0123456789abcdef' for char in reply['instance'])):
                    raise ValueError('invalid bridge response correlation')
                if reply['version'] != BRIDGE_VERSION:
                    self._invalidate(instance)
                    raise ProviderError('NOT_CONNECTED', '',
                        'BigQMT bridge protocol mismatch: service expects %s, strategy reports %s. '
                        'Install the same official release for the service and QMT strategy.'
                        % (BRIDGE_VERSION, reply['version']),
                        'sdk_execution', 'unknown' if mutation else 'not_applicable')
                if operation != 'ping' and reply['instance'] != instance:
                    raise ValueError('bridge instance changed during request')
                if time.monotonic() >= deadline:
                    raise TimeoutError('late bridge response')
                if client is not None:
                    self.pool.put(client)
                    client = None
            except TimeoutError as exc:
                # A single timeout does not prove the bridge instance is dead;
                # discard this pipe handle without invalidating global self.instance.
                # ConnectionManager invalidates after consecutive heartbeat failures.
                raise ProviderError('NOT_CONNECTED' if heartbeat else 'SOURCE_ERROR', '',
                                    'BigQMT bridge request timed out',
                                    'sdk_execution', 'unknown' if mutation else 'not_applicable') from exc
            except ProviderError:
                raise
            except (OSError, ValueError, TypeError, RuntimeError, RecursionError) as exc:
                self._invalidate(instance)
                message = 'BigQMT bridge exchange failed'
                if isinstance(exc, OSError) and exc.errno == 109:
                    message += (': pipe closed by strategy; check that the service and strategy '
                                'come from the same official release, then check strategy logs')
                raise ProviderError('NOT_CONNECTED', '', message,
                                    'sdk_execution', 'unknown' if mutation else 'not_applicable') from exc
            finally:
                if client is not None:
                    try:
                        client.close()
                    finally:
                        self.pool.put(None)
                        client = None
            if 'error' in reply:
                category = 'API_UNAVAILABLE' if reply['error'] == 'API_UNAVAILABLE' else 'SOURCE_ERROR'
                if reply['error'] in ('STALE_INSTANCE', 'STOPPED'):
                    category = 'NOT_CONNECTED'
                    self._invalidate(instance)
                raise ProviderError(category, '', 'BigQMT bridge operation failed: ' + str(reply['error']),
                                    'sdk_execution', 'unknown' if mutation else 'not_applicable')
            if operation == 'ping':
                if reply['result'] != {'runtime': 'bigqmt', 'read_only': False}:
                    raise ProviderError('NOT_CONNECTED', '', 'Unexpected BigQMT bridge runtime')
                with self.lock:
                    if self._invalidation_generation != invalidation_gen:
                        raise ProviderError('NOT_CONNECTED', '', 'BigQMT bridge was invalidated during ping')
                    self.instance = reply['instance']
            return reply['result']
        finally:
            with self.lock:
                setattr(self, counter, getattr(self, counter) - 1)
            slots.release()
