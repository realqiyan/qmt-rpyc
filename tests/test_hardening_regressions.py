"""Regression tests for blocking bugs and BigQMT/server hardening."""
import json
import threading
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from qmt_rpyc.adapters.bigqmt.bridge_queue import BRIDGE_VERSION, BridgeQueue, wire_dump
from qmt_rpyc.adapters.bigqmt.bridge_runtime import StrategyRuntime
from qmt_rpyc.adapters.bigqmt.connection import ConnectionManager
from qmt_rpyc.adapters.bigqmt.market import MarketAdapter
from qmt_rpyc.adapters.bigqmt.trading import TradingAdapter
from qmt_rpyc.adapters.bigqmt.transport import BridgeCapacityError, PipeTransport
from qmt_rpyc.adapters.bigqmt.winpipe import PipeServer
from qmt_rpyc.adapters.errors import ProviderError
from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage
from qmt_rpyc.contracts.downloads import DownloadProgress
from qmt_rpyc.contracts.market import DailyBar, DailyBarSeries, DailyBarsQuery, TradingDatesRequest
from qmt_rpyc.contracts.reference import DividendEvent, DividendQuery
from qmt_rpyc.contracts.trading import OrderRequest, OrdersRequest
from qmt_rpyc.server.draining import RequestGate
from qmt_rpyc.server.managed_protocol import ManagedConnection
from qmt_rpyc.storage.policy import Freshness, StorageConfig
from qmt_rpyc.storage.repository import Partition, Repository
from qmt_rpyc.storage.service import PersistentData
from qmt_rpyc.transport import codec


def test_download_progress_allows_none_instrument():
    progress = DownloadProgress(total=10, finished=3, instrument=None, message="working")
    assert progress.instrument is None
    with pytest.raises(ValueError):
        DownloadProgress(total=10, finished=3, instrument="", message="bad")


def test_client_cli_ctrl_c_returns_130_without_type_error(monkeypatch, capsys):
    from qmt_rpyc.cli import client as cli

    def interrupt(_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_cmd_check", interrupt)
    assert cli.main(["check"]) == 130
    payload = json.loads(capsys.readouterr().err)
    assert payload["status"] == "interrupted"


def test_managed_connection_exits_flush_loop_when_closed():
    class Root:
        _request_gate = None
    gate = RequestGate()
    Root._request_gate = gate
    conn = object.__new__(ManagedConnection)
    conn._local_root = Root()
    conn._sendlock = threading.Lock()
    conn._send_queue = [b"stuck-frame"]
    conn._closed = True

    def fake_super(self, seq, raw_args):
        return "ok"

    import rpyc.core.protocol
    orig = rpyc.core.protocol.Connection._dispatch_request
    try:
        rpyc.core.protocol.Connection._dispatch_request = fake_super
        assert conn._dispatch_request(1, ()) == "ok"
    finally:
        rpyc.core.protocol.Connection._dispatch_request = orig
    # Gate must not be leaked; drain should succeed immediately.
    gate.drain(None, 0.2)


def test_transport_timeout_preserves_instance_and_disconnect_wakes_manager():
    runtime = StrategyRuntime(SimpleNamespace(get_instrumentdetail=lambda c: {"ok": 1}), {})
    bridge = BridgeQueue(runtime)
    pump_lock = threading.Lock()
    mode = ["ok"]

    def exchange(name, raw, deadline):
        if mode[0] == "timeout":
            raise TimeoutError("single request timeout")
        if mode[0] == "disconnect_once":
            mode[0] = "ok"
            raise OSError(109, "pipe closed")
        with pump_lock:
            runtime.owner_thread = threading.get_ident()
            ticket = bridge.submit(raw)
            bridge.pump()
            return ticket.poll()

    transport = PipeTransport(exchange_fn=exchange)
    cm = ConnectionManager(heartbeat_interval=30, heartbeat_timeout=1, transport=transport)
    cm.probe()
    assert cm.get_health_status()["connected"] is True
    original_instance = transport.instance

    # Single business TimeoutError must NOT invalidate global instance.
    mode[0] = "timeout"
    with pytest.raises(ProviderError) as exc:
        transport.request("instrument", {"code": "000001.SZ"}, timeout=0.2)
    assert exc.value.category == "SOURCE_ERROR"
    assert transport.instance == original_instance
    assert cm.get_health_status()["connected"] is True

    # True disconnect invalidates instance and wakes ConnectionManager immediately.
    mode[0] = "ok"
    cm.start()
    try:
        time.sleep(0.05)  # Let _run() enter its 30s wait.
        mode[0] = "disconnect_once"
        with pytest.raises(ProviderError) as exc2:
            transport.request("instrument", {"code": "000001.SZ"})
        assert exc2.value.category == "NOT_CONNECTED"

        # ConnectionManager must wake immediately and reconnect (< 2s, not 30s).
        deadline = time.monotonic() + 2.0
        while not cm.get_health_status()["connected"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert cm.get_health_status()["connected"] is True
        assert transport.instance is not None
    finally:
        cm.stop()


def test_pipe_server_poll_replenishes_channels_with_first_false(monkeypatch):
    import qmt_rpyc.adapters.bigqmt.winpipe as wp

    created_first_flags = []

    class FakeChannel:
        def __init__(self, dll, name, bridge, first=False):
            created_first_flags.append(first)
            self.closed = False

        def tick(self):
            return True  # Close all channels on first poll

        def close(self):
            self.closed = True
            return True

    monkeypatch.setattr(wp, "PipeChannel", FakeChannel)
    monkeypatch.setattr(wp, "kernel32", lambda: object())
    monkeypatch.setattr(wp, "reap", lambda: 0)

    server = PipeServer("test_pipe", SimpleNamespace(stop=lambda: None))
    assert created_first_flags == [True, False, False, False]
    created_first_flags.clear()
    server.start()
    server.poll()
    # All 4 closed, then 4 replenished — all with first=False!
    assert created_first_flags == [False, False, False, False]


def test_bridge_queue_pump_skips_cancelled_tickets_without_consuming_max_calls():
    calls = []
    runtime = StrategyRuntime(SimpleNamespace(get_instrumentdetail=lambda c: calls.append(c) or {"code": c}), {})
    bridge = BridgeQueue(runtime)

    def submit_inst(code):
        raw = wire_dump(dict(
            version=BRIDGE_VERSION, instance=bridge.instance, id=f"{len(calls):032x}",
            operation="instrument", arguments={"code": code}, expires_at=time.time() + 10,
        ))
        return bridge.submit(raw)

    cancelled = [submit_inst(f"CANCEL_{i}") for i in range(6)]
    for t in cancelled:
        t.cancel()
    live = submit_inst("LIVE_1")
    bridge.pump(max_calls=1, budget_seconds=1.0)
    assert calls == ["LIVE_1"]
    assert live.poll() is not None


def test_missing_trading_and_option_apis_report_api_unavailable():
    runtime = StrategyRuntime(SimpleNamespace(), {})
    bridge = BridgeQueue(runtime)

    raw_trade = wire_dump(dict(
        version=BRIDGE_VERSION, instance=bridge.instance, id="a" * 32,
        operation="trade_read", arguments={"account": "A", "kind": "ACCOUNT", "cancelable_only": False},
        expires_at=time.time() + 10,
    ))
    ticket = bridge.submit(raw_trade)
    bridge.pump()
    reply = json.loads(ticket.poll())
    assert reply["result"] == {"ok": False, "error": "API_UNAVAILABLE", "outcome": "not_executed"}

    raw_opt = wire_dump(dict(
        version=BRIDGE_VERSION, instance=bridge.instance, id="b" * 32,
        operation="option_details", arguments={"codes": ["10000001.SHO"]},
        expires_at=time.time() + 10,
    ))
    ticket = bridge.submit(raw_opt)
    bridge.pump()
    reply = json.loads(ticket.poll())
    assert reply["error"] == "API_UNAVAILABLE"


def test_trading_hardening_rejected_empty_ref_float_tolerance_and_transient_retry():
    orders = []
    read_attempts = [0]

    def call_bridge(op, args, timeout=None):
        if op == "trade_submit":
            orders.append(dict(
                m_strAccountID="ACC1", m_strInstrumentID="510300", m_strExchangeID="SH",
                m_strOrderRef="", m_strOrderSysID="", m_strInsertDate="20260928",
                m_strInsertTime="93001", m_nOpType=23, m_nOrderPriceType=11,
                m_dLimitPrice=0.10000000000000002, m_nVolumeTotalOriginal=100,
                m_nVolumeTraded=0, m_dTradedPrice=0.0, m_nOrderStatus=57,
                m_strErrorMsg="insufficient cash", m_strSource="", m_strRemark=args["marker"],
            ))
            return {"ok": True, "data": {"native_return": 0, "before_refs": []}}
        if op == "trade_read":
            read_attempts[0] += 1
            if read_attempts[0] == 1:
                raise BridgeCapacityError()
            return {"ok": True, "data": {"account_type": 2, "rows": list(orders)}}
        raise AssertionError(op)

    fake_transport = SimpleNamespace(timeout=30, request=call_bridge)
    adapter = TradingAdapter(fake_transport, observation_seconds=1.0, sleep=lambda _t: None)
    result = adapter.submit_order(OrderRequest("ACC1", "510300.SH", "BUY", 100, "LIMIT", 0.1))
    assert result.status == "rejected"
    assert "insufficient cash" in result.reason
    assert read_attempts[0] == 2


def test_list_orders_handles_short_time_and_local_plus_broker_duplicate_ref():
    rows = [
        dict(m_strAccountID="ACC1", m_strInstrumentID="510300", m_strExchangeID="SH",
             m_strOrderRef="001", m_strOrderSysID="", m_strInsertDate="20260928",
             m_strInsertTime="93005", m_nOpType=23, m_nOrderPriceType=11, m_dLimitPrice=1.0,
             m_nVolumeTotalOriginal=100, m_nVolumeTraded=0, m_dTradedPrice=0.0,
             m_nOrderStatus=48, m_strErrorMsg="", m_strSource="", m_strRemark="m1"),
        dict(m_strAccountID="ACC1", m_strInstrumentID="510300", m_strExchangeID="SH",
             m_strOrderRef="001", m_strOrderSysID="SYS1", m_strInsertDate="20260928",
             m_strInsertTime="93005", m_nOpType=23, m_nOrderPriceType=11, m_dLimitPrice=1.0,
             m_nVolumeTotalOriginal=100, m_nVolumeTraded=0, m_dTradedPrice=0.0,
             m_nOrderStatus=50, m_strErrorMsg="", m_strSource="", m_strRemark="m1"),
    ]
    fake_transport = SimpleNamespace(
        timeout=30,
        request=lambda op, args, timeout=None: {"ok": True, "data": {"account_type": 2, "rows": rows}},
    )
    orders = TradingAdapter(fake_transport).list_orders(OrdersRequest("ACC1"))
    assert len(orders) == 1
    assert orders[0].exchange_order_id == "SYS1"
    assert orders[0].submitted_at.hour == 9 and orders[0].submitted_at.minute == 30


def test_market_daily_bars_chunks_large_batches():
    seen_chunks = []

    def get_daily_bars(codes, start, end, count, adjustment, fill_data):
        seen_chunks.append(len(codes))
        return {
            c: {
                "columns": ["open", "high", "low", "close", "volume", "amount",
                            "settelementPrice", "openInterest", "preClose", "suspendFlag", "time"],
                "index": ["20260928"],
                "data": [[10.0, 10.0, 10.0, 10.0, 100, 1000.0, 0.0, 0, 10.0, 0, 1790524800000]],
            }
            for c in codes
        }

    codes = tuple(f"{i:06d}.SH" for i in range(120))
    adapter = MarketAdapter(SimpleNamespace(get_daily_bars=get_daily_bars))
    result = adapter.get_daily_bars(DailyBarsQuery(codes, count=1))
    assert len(result.require_all()) == 120
    assert seen_chunks == [50, 50, 20]


def test_codec_decode_list_annotation():
    from typing import List
    assert codec.decode(List[int], [1, 2, 3]) == [1, 2, 3]


def test_bigqmt_dividend_coverage_does_not_freeze_future_dividends(tmp_path):
    from tests.test_persistent_storage import Source, START, END, NOW

    source = Source()
    day1_event = DividendEvent(END, NOW, 0.9, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    source.events = (day1_event,)
    config = StorageConfig.from_config({}, tmp_path)
    repo = Repository(config.path, config.source_scope)
    now = [NOW]
    ev = BigQmtCoverage(source, clock=lambda: now[0])
    # Direct assess must reject unbounded/open intervals.
    assert not ev.assess("dividend_events", DividendQuery("600000.SH"), source.events, date.min, date.max).reusable
    assert ev.assess("dividend_events", DividendQuery("600000.SH", START, END), source.events, START, END).reusable

    data = PersistentData(source.providers(), repo, config.policies, clock=lambda: now[0], evidence=ev)
    assert len(data.dividends(DividendQuery("600000.SH"))) == 1
    # Next day, a new dividend appears and must NOT be frozen out by cache.
    now[0] += timedelta(days=1)
    day2_event = DividendEvent(now[0].date(), now[0], 0.95, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0)
    source.events = (day1_event, day2_event)
    assert len(data.dividends(DividendQuery("600000.SH"))) == 2


def test_event_cutoff_with_suspension_days_derives_back_adjustment(tmp_path):
    from tests.test_persistent_storage import Source, START, END, NOW, bar

    source = Source()
    sessions = tuple(START + timedelta(days=i) for i in range(5))
    # Missing middle sessions (suspension)
    source.rows = (bar(START, 10.0), bar(END, 10.0))
    source.get_trading_dates = lambda req: tuple(
        d for d in sessions if (not req.start or d >= req.start) and (not req.end or d <= req.end)
    )
    source.events = (DividendEvent(END, NOW, 0.9, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0),)
    config = StorageConfig.from_config({}, tmp_path)
    repo = Repository(config.path, config.source_scope)
    ev = BigQmtCoverage(source, clock=lambda: NOW)
    data = PersistentData(source.providers(), repo, config.policies, clock=lambda: NOW, evidence=ev)

    query = DailyBarsQuery(("600000.SH",), START, END, adjustment="back", fill_data=False, event_cutoff=END)
    result = data.daily_bars(query).require_all()["600000.SH"]
    assert len(result.rows) == 2
    assert result.rows[-1].close == 11.0


def test_counted_and_non_refresh_fallback_do_not_erase_verified_coverage(tmp_path):
    from tests.test_persistent_storage import Source, START, END, NOW, bar

    source = Source()
    config = StorageConfig.from_config({}, tmp_path)
    repo = Repository(config.path, config.source_scope)
    ev = BigQmtCoverage(source, clock=lambda: NOW)
    data = PersistentData(source.providers(), repo, config.policies, clock=lambda: NOW, evidence=ev)

    # Seed verified trading_dates coverage
    data.trading_dates(TradingDatesRequest("SH", START, END))
    before = repo.read(Partition("trading_dates", "SH"), START, END, Freshness("forever"), NOW).coverage
    assert before == ((START, END),)
    # Counted trading_dates query must not wipe verified coverage
    data.trading_dates(TradingDatesRequest("SH", count=2))
    after = repo.read(Partition("trading_dates", "SH"), START, END, Freshness("forever"), NOW).coverage
    assert after == ((START, END),)

    # Seed verified daily_bars coverage [START, END]
    data.daily_bars(DailyBarsQuery(("600000.SH",), START, END, fill_data=False)).require_all()
    assert repo.read(Partition("daily_bars", "600000.SH"), START, END, Freshness("forever"), NOW).coverage == ((START, END),)
    # Refresh count=1 returning only today (no closed rows) must not wipe [START, END]
    today = NOW.date()
    source.rows = (bar(today, 12.0),)
    data.daily_bars(DailyBarsQuery(("600000.SH",), end=today, count=1, fill_data=False, refresh=True)).require_all()
    assert repo.read(Partition("daily_bars", "600000.SH"), START, END, Freshness("forever"), NOW).coverage == ((START, END),)


def test_connection_manager_invalidates_transport_when_exhausted_before_max_failures():
    runtime = StrategyRuntime(SimpleNamespace(), {})
    bridge = BridgeQueue(runtime)
    fail_ping = [False]

    def exchange(name, raw, deadline):
        if fail_ping[0]:
            raise TimeoutError("heartbeat timeout")
        runtime.owner_thread = threading.get_ident()
        ticket = bridge.submit(raw)
        bridge.pump()
        return ticket.poll()

    transport = PipeTransport(exchange_fn=exchange)
    cm = ConnectionManager(
        heartbeat_interval=0.05,
        heartbeat_timeout=0.5,
        heartbeat_max_failures=3,
        reconnect_max_attempts=1,
        transport=transport,
    )
    cm.probe()
    assert transport.instance is not None
    fail_ping[0] = True
    cm.start()
    try:
        cm.thread.join(2.0)
        assert not cm.thread.is_alive()
        assert cm.get_health_status()["connection_state"] == "exhausted"
        assert transport.instance is None
    finally:
        cm.stop()


def test_counted_front_with_event_cutoff_and_empty_rows_does_not_fail_on_old_gugai(tmp_path):
    from tests.test_persistent_storage import Source, END, NOW

    source = Source()
    source.rows = ()
    # Historical gugai event long before the query window
    gugai_day = date(2006, 5, 25)
    source.events = (
        DividendEvent(gugai_day, datetime(2006, 5, 25, tzinfo=timezone.utc), 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0),
    )
    config = StorageConfig.from_config({}, tmp_path)
    repo = Repository(config.path, config.source_scope)
    ev = BigQmtCoverage(source, clock=lambda: NOW)
    data = PersistentData(source.providers(), repo, config.policies, clock=lambda: NOW, evidence=ev)

    query = DailyBarsQuery(("600000.SH",), end=END, count=5, adjustment="front", fill_data=False, event_cutoff=END)
    result = data.daily_bars(query).require_all()["600000.SH"]
    assert result.rows == ()
    assert result.adjustment == "front"


def test_dividend_state_hit_respects_shorter_dividend_events_ttl(tmp_path):
    from tests.test_persistent_storage import Source, END, NOW

    source = Source()
    event = DividendEvent(END, NOW, 0.9, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    source.events = (event,)
    config = StorageConfig.from_config({"cache_policies": {"dividend_events": 1}}, tmp_path)
    repo = Repository(config.path, config.source_scope)
    now = [NOW]
    ev = BigQmtCoverage(source, clock=lambda: now[0])
    data = PersistentData(source.providers(), repo, config.policies, clock=lambda: now[0], evidence=ev)

    assert len(data.dividends(DividendQuery("600000.SH"))) == 1
    # After 2 seconds (same Shanghai day), dividend_events TTL expired while adjustment_events ('day') has not.
    # Must re-fetch instead of returning an empty cached hit.
    now[0] += timedelta(seconds=2)
    assert len(data.dividends(DividendQuery("600000.SH"))) == 1
    assert sum(1 for kind, _ in source.calls if kind == "events") == 2
