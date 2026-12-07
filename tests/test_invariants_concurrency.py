"""Formal concurrency, lock-ordering, and transport safety proofs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import random
import threading
from types import SimpleNamespace

import pytest

from qmt_rpyc.adapters.bigqmt import winpipe as pipe
from qmt_rpyc.adapters.bigqmt.bridge_queue import BRIDGE_VERSION, BridgeQueue, Ticket, wire_dump
from qmt_rpyc.adapters.bigqmt.bridge_runtime import StrategyRuntime
from qmt_rpyc.adapters.bigqmt.transport import PipeTransport
from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.storage.concurrency import PartitionLocks


# ---------------------------------------------------------------------------
# 5. Bridge & transport concurrency/safety proofs
# ---------------------------------------------------------------------------


def _bridge_request(bridge, operation='ping', arguments=None, **overrides):
    payload = dict(
        version=BRIDGE_VERSION,
        instance=bridge.instance,
        id='a' * 32,
        expires_at=110.0,
        operation=operation,
        arguments=arguments or {},
    )
    payload.update(overrides)
    return wire_dump(payload)


def test_bridge_queue_fsm_stopped_tickets_and_huge_expires_at():
    now = [100.0]
    bridge = BridgeQueue(StrategyRuntime(SimpleNamespace(), {}), clock=lambda: now[0], wall_clock=lambda: now[0])

    # Huge / non-finite / bool expires_at rejected cleanly with ValueError (never OverflowError)
    for bad_exp in (10**400, -10**400, True, False, '110'):
        raw = _bridge_request(bridge, expires_at=bad_exp)
        with pytest.raises(ValueError):
            bridge.submit(raw)
    assert bridge.pending.empty()

    # PipeChannel.tick handles huge expires_at cleanly by closing the channel instead of crashing
    closed = []
    huge_raw = _bridge_request(bridge, expires_at=10**400)
    channel = pipe.PipeChannel.__new__(pipe.PipeChannel)
    channel.closing, channel.ticket, channel.reply = False, None, None
    channel.dll, channel.handle = object(), 1
    channel.bridge = bridge
    channel.close = lambda: closed.append(True) or True
    channel.pending = SimpleNamespace(
        kind='read',
        poll=lambda: True,
        close_event=lambda: None,
        error=0,
        buffer=SimpleNamespace(raw=huge_raw),
        count=SimpleNamespace(value=len(huge_raw)),
    )
    assert channel.tick() is True
    assert closed == [True]

    # Stop cancels queued tickets with terminal STOPPED error (no hang on poll)
    t_queued = bridge.submit(_bridge_request(bridge))
    t_dequeued_claim = bridge.submit(_bridge_request(bridge, id='b' * 32))
    t_dequeued_poll = bridge.submit(_bridge_request(bridge, id='c' * 32))
    # Pull the latter two out of pending to simulate dequeue-before-stop races
    assert bridge.pending.get_nowait() is t_queued
    assert bridge.pending.get_nowait() is t_dequeued_claim
    assert bridge.pending.get_nowait() is t_dequeued_poll
    bridge.pending.put_nowait(t_queued)

    bridge.stop()

    assert t_queued.state == 'cancelled'
    assert json.loads(t_queued.poll())['error'] == 'STOPPED'

    assert not t_dequeued_claim.claim()
    assert t_dequeued_claim.state == 'cancelled'
    assert json.loads(t_dequeued_claim.poll())['error'] == 'STOPPED'

    assert json.loads(t_dequeued_poll.poll())['error'] == 'STOPPED'
    assert t_dequeued_poll.state == 'cancelled'

    # Direct ticket.cancel() (e.g., channel disconnect) still yields None and state == 'cancelled'
    bridge2 = BridgeQueue(StrategyRuntime(SimpleNamespace(), {}), clock=lambda: now[0], wall_clock=lambda: now[0])
    t_cancelled = bridge2.submit(_bridge_request(bridge2))
    t_cancelled.cancel()
    assert t_cancelled.state == 'cancelled' and t_cancelled.poll() is None


def test_bridge_queue_strict_lock_order_proof():
    """Verify BridgeQueue.lock -> Ticket.lock is never inverted under concurrent operations."""
    now = [100.0]
    violations = []
    tls = threading.local()

    class TrackedLock:
        def __init__(self, rank):
            self._lock = threading.Lock()
            self._rank = rank

        def __enter__(self):
            held = getattr(tls, 'held', None)
            if held is None:
                held = []
                tls.held = held
            if held and held[-1] > self._rank:
                violations.append((tuple(held), self._rank))
            self._lock.acquire()
            held.append(self._rank)
            return self

        def __exit__(self, *exc):
            tls.held.pop()
            self._lock.release()

    bridge = BridgeQueue(StrategyRuntime(SimpleNamespace(), {}), capacity=64,
                         clock=lambda: now[0], wall_clock=lambda: now[0])
    bridge.lock = TrackedLock(1)

    tickets = []
    for i in range(20):
        t = bridge.submit(_bridge_request(bridge, id=f'{i:032x}'))
        t.lock = TrackedLock(2)
        tickets.append(t)

    def poller():
        for _ in range(10):
            for t in tickets:
                t.poll()

    def stopper():
        bridge.stop()

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_poll = pool.submit(poller)
        bridge.pump(max_calls=5, budget_seconds=1.0)
        f_stop = pool.submit(stopper)
        bridge.pump(max_calls=5, budget_seconds=1.0)
        f_poll.result()
        f_stop.result()

    assert violations == []


def test_pipe_transport_timeout_validation_and_ping_invalidate_race():
    # Reject invalid timeouts in __init__ and request()
    bad_timeouts = (float('nan'), float('inf'), float('-inf'), 0, -1, -0.001, True, False, '1', 10**400)
    for bad in bad_timeouts:
        with pytest.raises(ValueError):
            PipeTransport(timeout=bad)

    t = PipeTransport(exchange_fn=lambda *a: b'')
    for bad in bad_timeouts:
        with pytest.raises(ValueError):
            t.request('ping', {}, timeout=bad)

    # Ping vs _invalidate race cannot resurrect an invalidated instance
    old_instance = '1' * 32
    new_instance = '2' * 32
    ping_entered = threading.Event()
    allow_ping_return = threading.Event()
    mode = ['connect']

    def racing_exchange(name, raw, deadline):
        req = json.loads(raw)
        if mode[0] == 'connect':
            return wire_dump(dict(
                version=BRIDGE_VERSION, instance=old_instance, id=req['id'],
                result={'runtime': 'bigqmt', 'read_only': False},
            ))
        if mode[0] == 'race_old':
            ping_entered.set()
            assert allow_ping_return.wait(2.0)
            return wire_dump(dict(
                version=BRIDGE_VERSION, instance=old_instance, id=req['id'],
                result={'runtime': 'bigqmt', 'read_only': False},
            ))
        if mode[0] == 'timeout':
            raise TimeoutError('transient timeout')
        return wire_dump(dict(
            version=BRIDGE_VERSION, instance=new_instance, id=req['id'],
            result={'runtime': 'bigqmt', 'read_only': False},
        ))

    transport = PipeTransport(exchange_fn=racing_exchange)
    assert transport.request('ping', {}) == {'runtime': 'bigqmt', 'read_only': False}
    assert transport.instance == old_instance

    # TimeoutError must NOT clear transport.instance
    mode[0] = 'timeout'
    with pytest.raises(ProviderError) as err_timeout:
        transport.request('instrument', {'code': '600000.SH'})
    assert err_timeout.value.category == 'SOURCE_ERROR'
    assert transport.instance == old_instance
    with pytest.raises(ProviderError) as ping_timeout:
        transport.request('ping', {})
    assert ping_timeout.value.category == 'NOT_CONNECTED'
    assert transport.instance == old_instance

    # Race: ping begins before _invalidate(old_instance), returns after _invalidate -> must NOT resurrect
    mode[0] = 'race_old'
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(transport.request, 'ping', {})
        assert ping_entered.wait(2.0)
        transport._invalidate(old_instance)
        assert transport.instance is None
        allow_ping_return.set()
        with pytest.raises(ProviderError) as race_err:
            fut.result(timeout=2.0)
        assert race_err.value.category == 'NOT_CONNECTED'
    assert transport.instance is None

    # A fresh ping started after invalidation succeeds cleanly
    mode[0] = 'reconnect'
    assert transport.request('ping', {}) == {'runtime': 'bigqmt', 'read_only': False}
    assert transport.instance == new_instance


def test_partition_locks_refcount_cleanup_and_deadlock_freedom():
    locks = PartitionLocks()

    # Normal, nested re-entrant, and exceptional exits always drop refcount back to 0
    with locks.hold(('security', 'A')):
        with locks.hold(('security', 'A')):
            assert ('security', 'A') in locks._entries
    assert locks._entries == {}

    with pytest.raises(RuntimeError, match='boom'):
        with locks.hold(('security', 'B')):
            raise RuntimeError('boom')
    assert locks._entries == {}

    # Concurrent overlapping sorted batches must never deadlock and leave zero leaked entries
    keys = tuple(('security', f'{i:02d}') for i in range(8))
    rng_seeds = list(range(16))

    def worker(seed):
        rng = random.Random(seed)
        for step in range(40):
            batch = sorted(rng.sample(keys, k=rng.randint(2, 5)))
            try:
                with ExitStack() as stack:
                    for key in batch:
                        stack.enter_context(locks.hold(key))
                    if step % 13 == 0:
                        raise RuntimeError('injected')
            except RuntimeError:
                pass

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(worker, s) for s in rng_seeds]
        for fut in futures:
            fut.result(timeout=10.0)

    assert locks._entries == {}
