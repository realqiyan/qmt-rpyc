"""Property-based regressions for WinPipe handles, PipeServer, PipeTransport, BridgeQueue, and ConnectionManager (Q5-Q6)."""
import logging
import random
import threading
import time
from types import SimpleNamespace

import pytest

from qmt_rpyc.adapters.bigqmt import winpipe as pipe
from qmt_rpyc.adapters.bigqmt.bridge_queue import BRIDGE_VERSION, BridgeQueue, wire_dump, wire_load
from qmt_rpyc.adapters.bigqmt.bridge_runtime import ARGUMENTS
from qmt_rpyc.adapters.bigqmt.connection import ConnectionManager, _is_connection_unavailable
from qmt_rpyc.adapters.bigqmt.transport import BridgeCapacityError, PipeTransport, _validate_timeout
from qmt_rpyc.adapters.errors import ProviderError


# ===========================================================================
# Cluster Q5 (8544b34, 632a42e, f653d66): Pipe handles, PipeServer, Transport
# ===========================================================================


def test_q5_handle_owner_retain_reap_interleaved_lifecycle_never_leaks(monkeypatch):
    """Commits 632a42e, 8544b34: 100 random close/__del__/retain/reap interleavings never leak."""
    rng = random.Random(50501)
    local_retained = []
    monkeypatch.setattr(pipe, "_retained", local_retained)
    monkeypatch.setattr(pipe.ctypes, "get_last_error", lambda: 6, raising=False)

    for trial in range(100):
        local_retained.clear()
        n = rng.randint(1, 12)
        closed_handles = []
        owners = []

        for idx in range(n):
            handle_id = trial * 100 + idx + 1
            polls_until_done = rng.randint(0, 6)
            close_fails_left = [rng.randint(0, 2)]

            class _DelayedPending:
                def __init__(self, remaining):
                    self.remaining = remaining
                    self.done = remaining == 0
                    self.cancelled = False
                    self.event_closed = False

                def cancel(self):
                    self.cancelled = True

                def poll(self):
                    if not self.done:
                        self.remaining -= 1
                        if self.remaining <= 0:
                            self.done = True
                    return self.done

                def close_event(self):
                    assert self.done, "close_event called before poll completed"
                    assert not self.event_closed, "close_event called twice"
                    self.event_closed = True

            def make_close_handle(hid, fails_box, owner_ref):
                def _close_handle(h):
                    assert h == hid
                    assert owner_ref[0].pending is None, "CloseHandle called while pending still active"
                    if fails_box[0] > 0:
                        fails_box[0] -= 1
                        return False
                    closed_handles.append(h)
                    return True
                return _close_handle

            owner_ref = [None]
            dll = SimpleNamespace(CloseHandle=make_close_handle(handle_id, close_fails_left, owner_ref))
            owner = pipe.HandleOwner(dll, handle_id)
            owner_ref[0] = owner
            if polls_until_done > 0:
                owner.pending = _DelayedPending(polls_until_done)
            owners.append((owner, handle_id))

        # Randomly interleave close(), __del__(), retain(), and reap().
        for _ in range(rng.randint(15, 45)):
            action = rng.choice(["close", "del", "retain", "reap"])
            if action == "reap":
                pipe.reap()
            else:
                owner, _ = rng.choice(owners)
                if action == "close":
                    if not owner.close():
                        pipe.retain(owner)
                elif action == "del":
                    owner.__del__()
                else:
                    pipe.retain(owner)

        # Ensure every owner was requested to close or retained, then drive reap to completion.
        for owner, _ in owners:
            if owner.handle is not None or owner.pending is not None:
                if not owner.close():
                    pipe.retain(owner)

        guard = 0
        while pipe.reap() > 0:
            guard += 1
            assert guard < 50, "reap failed to converge"

        assert local_retained == []
        for owner, hid in owners:
            assert owner.pending is None
            assert owner.handle is None
        assert sorted(closed_handles) == sorted(hid for _, hid in owners)


def test_q5_pipe_server_poll_exception_isolation_and_concurrent_stop_safety(monkeypatch):
    """Commits 8544b34, 632a42e, f653d66: poll() survives exceptions and never touches channels after stop()."""
    rng = random.Random(50502)
    local_retained = []
    monkeypatch.setattr(pipe, "_retained", local_retained)

    for trial in range(60):
        local_retained.clear()
        server = pipe.PipeServer.__new__(pipe.PipeServer)
        server.name = f"pipe_q5_{trial}"
        server.dll = object()
        server.lock = threading.RLock()
        server.stopping = threading.Event()
        stopped_flag = [False]
        bridge_stopped = [0]
        server.bridge = SimpleNamespace(stop=lambda: bridge_stopped.__setitem__(0, bridge_stopped[0] + 1))

        class _ChaosChannel:
            def __init__(self, fail_mode, close_result):
                self.fail_mode = fail_mode
                self.close_result = close_result
                self.closed = False
                self.ticks = 0

            def tick(self):
                assert not stopped_flag[0], "tick() called after stop() completed"
                self.ticks += 1
                if self.fail_mode == "raise":
                    raise rng.choice([OSError(109, "pipe"), RuntimeError("boom"), ValueError("bad")])
                if self.fail_mode == "close_self":
                    self.closed = True
                    return True
                return False

            def close(self):
                self.closed = True
                return self.close_result

        max_conns = rng.randint(1, 4)
        monkeypatch.setattr(pipe, "MAX_CONNECTIONS", max_conns)

        def fake_channel_factory(dll, name, bridge, first=False):
            if rng.random() < 0.4:
                raise OSError(5, "transient create failure")
            return _ChaosChannel(rng.choice(["ok", "raise", "close_self"]), rng.choice([True, False]))

        monkeypatch.setattr(pipe, "PipeChannel", fake_channel_factory)
        server.channels = [
            _ChaosChannel(rng.choice(["ok", "raise", "close_self"]), rng.choice([True, False]))
            for _ in range(max_conns)
        ]

        # Run poll() and concurrent stop() from a sibling thread.
        errors = []

        def poller():
            try:
                for _ in range(rng.randint(3, 8)):
                    server.poll()
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=poller)
        t.start()
        if rng.random() < 0.5:
            server.poll()
        server.stop()
        stopped_flag[0] = True
        t.join(timeout=2.0)

        assert errors == []
        assert bridge_stopped[0] == 1
        assert server.channels == []

        # Post-stop polls must be pure no-ops and never spawn or tick channels.
        for _ in range(3):
            server.poll()
        assert server.channels == []
        # Every unfinished channel whose close() returned False was retained.
        for ch in local_retained:
            assert ch.closed is True


def test_q5_pipe_transport_timeout_preserves_instance_and_invalidates_at_most_once():
    """Commits 8544b34, f653d66: TimeoutError preserves instance; OSError/change invalidates <=1x per instance."""
    rng = random.Random(50503)

    for trial in range(100):
        current_instance = f"{rng.getrandbits(128):032x}"
        next_action = ["ok"]
        invalidations = []

        def exchange(name, raw, deadline):
            req = wire_load(raw, 65536)
            act = next_action[0]
            if req["operation"] == "ping":
                if act == "invalidate_mid_ping":
                    transport.invalidate()
                return wire_dump({
                    "version": BRIDGE_VERSION,
                    "instance": current_instance,
                    "id": req["id"],
                    "result": {"runtime": "bigqmt", "read_only": False},
                })
            if act == "timeout":
                raise TimeoutError("single slow call")
            if act == "oserror":
                raise OSError(rng.choice([2, 109, 231, 232, 5]), "pipe failure")
            if act == "instance_change":
                other = f"{(int(current_instance, 16) ^ 1):032x}"
                return wire_dump({
                    "version": BRIDGE_VERSION,
                    "instance": other,
                    "id": req["id"],
                    "result": {"ok": 1},
                })
            if act in ("STALE_INSTANCE", "STOPPED"):
                return wire_dump({
                    "version": BRIDGE_VERSION,
                    "instance": current_instance,
                    "id": req["id"],
                    "error": act,
                })
            return wire_dump({
                "version": BRIDGE_VERSION,
                "instance": current_instance,
                "id": req["id"],
                "result": {"ok": 1},
            })

        transport = PipeTransport(timeout=5, exchange_fn=exchange)
        transport.set_on_invalidate(lambda: invalidations.append(1))

        # Connect via ping.
        next_action[0] = "ok"
        transport.request("ping", {})
        assert transport.instance == current_instance
        inv_before = len(invalidations)

        # Arbitrary number of business TimeoutErrors preserve instance & trigger 0 invalidations.
        for _ in range(rng.randint(1, 4)):
            next_action[0] = "timeout"
            with pytest.raises(ProviderError) as exc:
                transport.request("instrument", {"code": "000001.SZ"}, timeout=1.0)
            assert exc.value.category == "SOURCE_ERROR"
            assert transport.instance == current_instance
            assert len(invalidations) == inv_before

        # Fatal failure invalidates instance and invokes _on_invalidate at most once.
        fatal = rng.choice(["oserror", "instance_change", "STALE_INSTANCE", "STOPPED"])
        next_action[0] = fatal
        with pytest.raises(ProviderError) as exc:
            transport.request("instrument", {"code": "000001.SZ"}, timeout=1.0)
        assert exc.value.category == "NOT_CONNECTED"
        assert transport.instance is None
        assert len(invalidations) == inv_before + 1

        # Repeated manual invalidate() calls on the already-invalidated instance must NOT refire.
        for _ in range(3):
            transport.invalidate()
        assert len(invalidations) == inv_before + 1

        # Mid-ping invalidation must not install a stale instance.
        if trial % 4 == 0:
            next_action[0] = "ok"
            transport.request("ping", {})
            next_action[0] = "invalidate_mid_ping"
            with pytest.raises(ProviderError) as exc:
                transport.request("ping", {})
            assert exc.value.category == "NOT_CONNECTED"
            assert transport.instance is None


# ===========================================================================
# Cluster Q6 (4f9cf22, 3a5c373): BridgeQueue mismatch, error class, ConnMgr
# ===========================================================================


def test_q6_bridge_queue_version_mismatch_returns_protocol_mismatch_ticket():
    """Commit 4f9cf22: any version != BRIDGE_VERSION returns completed PROTOCOL_MISMATCH preserving id."""
    rng = random.Random(60601)
    ops = sorted(ARGUMENTS)

    runtime = SimpleNamespace(owner_thread=threading.get_ident(), dispatch=lambda *a: pytest.fail("must not dispatch"))
    bridge = BridgeQueue(runtime, capacity=8)

    # Boundary versions + 150 randomized mismatched versions.
    bad_versions = [-100, -1, 0, BRIDGE_VERSION - 1, BRIDGE_VERSION + 1, 999999]
    while len(bad_versions) < 150:
        v = rng.randint(-1000, 1000)
        if v != BRIDGE_VERSION:
            bad_versions.append(v)

    for version in bad_versions:
        op = rng.choice(ops)
        req_id = f"{rng.getrandbits(128):032x}"
        req = {
            "version": version,
            "instance": rng.choice([None, bridge.instance, f"{rng.getrandbits(128):032x}"]),
            "id": req_id,
            "operation": op,
            "arguments": {arg_name: None for arg_name in ARGUMENTS[op]},
            "expires_at": time.time() + rng.uniform(-10.0, 60.0),
        }
        ticket = bridge.submit(wire_dump(req))
        assert ticket.state == "done"
        raw_reply = ticket.poll()
        assert raw_reply is not None
        reply = wire_load(raw_reply, 65536)
        assert reply["error"] == "PROTOCOL_MISMATCH"
        assert reply["id"] == req_id
        assert reply["version"] == BRIDGE_VERSION
        assert reply["instance"] == bridge.instance
        assert bridge.pending.empty()


def test_q6_is_connection_unavailable_exact_classification():
    """Commit 3a5c373: _is_connection_unavailable exact classification across 200 random errors."""
    rng = random.Random(60602)
    unavailable_errnos = {2, 109, 231, 232, 233}
    categories = ("NOT_CONNECTED", "SOURCE_ERROR", "API_UNAVAILABLE", "INVALID_ARGUMENTS", "INTERNAL_ERROR")
    conn_subclasses = (ConnectionError, BrokenPipeError, ConnectionResetError, ConnectionRefusedError)

    class _PlainOSError(OSError):
        """OSError subclass that bypasses errno-based platform subclass dispatch."""

    # Explicit boundary checks for every unavailable errno + neighbors.
    for errno_val in (0, 1, 2, 3, 5, 13, 108, 109, 110, 230, 231, 232, 233, 234):
        err = ProviderError("NOT_CONNECTED", "op", "msg")
        err.__cause__ = _PlainOSError(errno_val, "os")
        assert _is_connection_unavailable(err) is (errno_val in unavailable_errnos)

    for _ in range(200):
        kind = rng.choice(["provider", "provider", "provider", "non_provider"])
        cause_kind = rng.choice(["timeout", "conn", "os_known", "os_other", "value", "none"])
        if cause_kind == "timeout":
            cause = TimeoutError("timed out")
        elif cause_kind == "conn":
            cause = rng.choice(conn_subclasses)("conn lost")
        elif cause_kind == "os_known":
            cause = _PlainOSError(rng.choice(sorted(unavailable_errnos)), "pipe")
        elif cause_kind == "os_other":
            eno = rng.choice([1, 5, 13, 22, 32, 50, 99, 500, 10054])
            cause = _PlainOSError(eno, "other")
        elif cause_kind == "value":
            cause = ValueError("protocol mismatch")
        else:
            cause = None

        if kind == "non_provider":
            exc = rng.choice([OSError(2, "raw"), TimeoutError("raw"), RuntimeError("raw")])
            exc.__cause__ = cause
            assert _is_connection_unavailable(exc) is False
            continue

        cat = rng.choice(categories)
        exc = ProviderError(cat, "op", "msg")
        exc.__cause__ = cause
        expected = (
            cat == "NOT_CONNECTED"
            and (
                isinstance(cause, (TimeoutError, ConnectionError))
                or (isinstance(cause, OSError) and cause.errno in unavailable_errnos)
            )
        )
        assert _is_connection_unavailable(exc) is expected


def test_q6_connection_manager_exhaustion_and_capacity_budget_isolation():
    """Commits 3a5c373, f653d66: exhausted after exact max_attempts; BridgeCapacityError never counts."""
    rng = random.Random(60603)

    for _ in range(80):
        max_attempts = rng.randint(1, 8)
        max_failures = rng.randint(1, max(1, max_attempts))
        # Build a sequence containing optional initial success, interleaved capacity waits, and failures.
        events = []
        if rng.random() < 0.4:
            events.append("ok")
        cap_count = rng.randint(0, 10)
        # Interleave capacity errors randomly before the final max_attempts-th failure,
        # so every capacity error executes and none of them increments cm.failures.
        pool = ["fail"] * (max_attempts - 1) + ["capacity"] * cap_count
        rng.shuffle(pool)
        pool.append("fail")
        events.extend(pool)
        # Sentinel to detect any extra probe after exhaustion.
        events.append("must_not_run")

        step = [0]
        invalidation_calls = [0]

        class _FakeTransport:
            timeout = 5
            instance = "a" * 32

            def set_on_invalidate(self, cb):
                self._cb = cb

            def invalidate(self):
                if self.instance is not None:
                    self.instance = None
                    invalidation_calls[0] += 1

            def request(self, op, args, timeout=None):
                idx = step[0]
                step[0] += 1
                ev = events[idx]
                assert ev != "must_not_run", "ConnectionManager kept probing after exhaustion"
                if ev == "ok":
                    self.instance = "a" * 32
                    return {"runtime": "bigqmt", "read_only": False}
                if ev == "capacity":
                    raise BridgeCapacityError()
                err = ProviderError("NOT_CONNECTED", "", "unavailable")
                err.__cause__ = TimeoutError("timeout")
                raise err

        transport = _FakeTransport()
        cm = ConnectionManager(
            heartbeat_interval=0.01,
            heartbeat_timeout=0.5,
            heartbeat_max_failures=max_failures,
            reconnect_max_attempts=max_attempts,
            transport=transport,
        )
        # Run _run() synchronously with zero sleeping for 100% deterministic, instant execution.
        cm.stopping.wait = lambda _timeout=None: False
        cm._run()

        assert cm.state == "exhausted"
        assert cm.failures == max_attempts
        assert transport.instance is None
        assert step[0] == len(events) - 1  # All events before sentinel consumed, sentinel untouched.


