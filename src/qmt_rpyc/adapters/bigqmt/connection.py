"""Independent bridge health; RPC startup never waits for a running strategy."""
import logging
import threading
import time
from datetime import datetime, timezone

from qmt_rpyc.adapters.errors import ProviderError

from .transport import DEFAULT_REQUEST_TIMEOUT, BridgeCapacityError, PipeTransport
from .winpipe import DEFAULT_PIPE

logger = logging.getLogger(__name__)


class _WakeableStopEvent:
    """Stop event that can wake a sleeping wait() early without setting stopped."""

    def __init__(self):
        self._cond = threading.Condition()
        self._stopped = False
        self._woken = False

    def is_set(self):
        return self._stopped

    def set(self):
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    def wake(self):
        with self._cond:
            self._woken = True
            self._cond.notify_all()

    def wait(self, timeout=None):
        with self._cond:
            if not self._stopped and not self._woken:
                self._cond.wait(timeout)
            self._woken = False
            return self._stopped


def _is_connection_unavailable(exc):
    if not isinstance(exc, ProviderError) or exc.category != 'NOT_CONNECTED':
        return False
    cause = exc.__cause__
    # Missing/busy/closed pipes are normal while QMT starts or restarts.
    # Protocol, permission and malformed-response failures remain diagnostic errors.
    return (isinstance(cause, (TimeoutError, ConnectionError))
            or isinstance(cause, OSError) and cause.errno in (2, 109, 231, 232, 233))


class ConnectionManager:
    def __init__(self, path='', session_id=1, account_id='', heartbeat_interval=30,
                 heartbeat_timeout=5, heartbeat_max_failures=3, reconnect_max_attempts=0,
                 pipe_name=DEFAULT_PIPE, request_timeout=DEFAULT_REQUEST_TIMEOUT, transport=None):
        # Common constructor arguments do not imply dependence on QMT userdata,
        # an SDK session or an account. The owned read-only bridge needs none.
        self.transport = transport or PipeTransport(pipe_name, request_timeout)
        self.interval, self.timeout = heartbeat_interval, heartbeat_timeout
        self.max_failures = max(1, heartbeat_max_failures)
        self.max_attempts = reconnect_max_attempts
        self.lock = threading.Lock()
        self.stopping = _WakeableStopEvent()
        self.thread = None
        self.started = time.monotonic()
        self.state, self.error, self.heartbeat = 'uninitialized', '', ''
        self.failures = 0
        if hasattr(self.transport, 'set_on_invalidate'):
            self.transport.set_on_invalidate(self._on_transport_invalidated)

    def _on_transport_invalidated(self):
        with self.lock:
            was_connected = self.state == 'connected'
            if was_connected:
                self.state = 'disconnected'
                self.error = 'BigQMT bridge connection lost'
        if was_connected:
            logger.warning('QMT bridge connection lost; waiting for QMT and its bridge strategy')
        if threading.current_thread() is not self.thread:
            self.stopping.wake()

    def start(self):
        if self.thread is not None:
            raise RuntimeError('connection manager already started')
        self.thread = threading.Thread(target=self._run, name='bigqmt-bridge-health', daemon=True)
        self.thread.start()

    def probe(self):
        self.transport.request('ping', {}, timeout=self.timeout)
        with self.lock:
            was_connected = self.state == 'connected'
            previous_failures = self.failures
            self.failures = 0
            self.state, self.error = 'connected', ''
            self.heartbeat = datetime.now(timezone.utc).isoformat()
        if not was_connected:
            logger.info('QMT bridge connected; ready to accept requests')
        elif previous_failures > 0:
            logger.info('QMT bridge heartbeat recovered after %d failed attempt(s)', previous_failures)
        return True

    def _run(self):
        while not self.stopping.is_set():
            try:
                self.probe()
            except BridgeCapacityError:
                # A local wait did not reach QMT. It is not evidence of a lost
                # strategy and must not consume the reconnection failure budget.
                logger.info('BigQMT heartbeat deferred: local capacity is busy')
            except Exception as exc:
                should_invalidate = False
                with self.lock:
                    was_connected = self.state == 'connected'
                    self.failures += 1
                    self.error = str(exc) if isinstance(exc, ProviderError) else 'BigQMT strategy bridge is unavailable'
                    instance_lost = getattr(self.transport, 'instance', None) is None
                    exhausted = self.max_attempts and self.failures >= self.max_attempts
                    if not was_connected or instance_lost or self.failures >= self.max_failures or exhausted:
                        self.state = 'disconnected'
                        should_invalidate = not instance_lost
                    if exhausted:
                        self.state = 'exhausted'
                    disconnected_now = self.state != 'connected'
                if should_invalidate and hasattr(self.transport, 'invalidate'):
                    self.transport.invalidate()
                if _is_connection_unavailable(exc):
                    if was_connected and disconnected_now:
                        logger.warning('QMT bridge connection lost; waiting for QMT and its bridge strategy')
                    if not exhausted:
                        logger.info('Waiting for QMT bridge strategy; retrying in %ss (attempt %d)',
                                    self.interval, self.failures)
                    logger.debug('QMT bridge connection unavailable', exc_info=True)
                else:
                    logger.warning('BigQMT bridge heartbeat failed', exc_info=True)
                if exhausted:
                    logger.error('QMT bridge retry limit (%d) reached; automatic retries stopped. '
                                 'Restart the service after QMT and its bridge strategy are ready',
                                 self.max_attempts)
                    return
            self.stopping.wait(self.interval)

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join(min(self.timeout, self.transport.timeout) + 1)
        if hasattr(self.transport, 'close_pool'):
            self.transport.close_pool()
        with self.lock:
            self.state = 'stopped'

    def get_health_status(self):
        with self.lock:
            return dict(connected=self.state == 'connected', trader_available=self.state == 'connected',
                connection_state=self.state, last_connection_error=self.error,
                last_heartbeat=self.heartbeat, heartbeat_failures=self.failures,
                consecutive_failures=self.failures, reconnect_attempts=None,
                uptime_seconds=time.monotonic() - self.started, next_retry_at=None)
