"""Start a real listener while the bridge is offline, then recover on the same RPC."""
import threading
import time

from qmt_rpyc import QmtClient
from qmt_rpyc.adapters.bigqmt.bridge_queue import BridgeQueue
from qmt_rpyc.adapters.bigqmt.bridge_runtime import StrategyRuntime
from qmt_rpyc.adapters.bigqmt.connection import ConnectionManager
from qmt_rpyc.adapters.bigqmt.transport import PipeTransport
from qmt_rpyc.server.main import start_server
from tests.fixtures import SyntheticQmtContext, make_trading_api
from tests.test_main import _config


def test_cold_rpc_start_and_recovery_without_existing_server(monkeypatch, tmp_path):
    import rpyc.utils.server

    context = SyntheticQmtContext()
    api, _ = make_trading_api("ACC1")
    runtime = StrategyRuntime(context, api)
    bridge = BridgeQueue(runtime)
    pump_lock = threading.Lock()

    ready = threading.Event()
    maintenance = threading.Event()
    maintenance.set()
    failed_once = threading.Event()
    listeners = []
    errors = []
    real_server = rpyc.utils.server.ThreadedServer

    def exchange(name, raw, deadline):
        if maintenance.is_set():
            failed_once.set()
            raise OSError(2, "bridge pipe offline")
        with pump_lock:
            runtime.owner_thread = threading.get_ident()
            ticket = bridge.submit(raw)
            bridge.pump()
            return ticket.poll()

    original_init = ConnectionManager.__init__

    def patched_init(self, **kwargs):
        kwargs["transport"] = PipeTransport(exchange_fn=exchange)
        kwargs["heartbeat_interval"] = 0.02
        original_init(self, **kwargs)

    class CapturedServer(real_server):
        def _listen(self):
            super()._listen()
            listeners.append(self)
            ready.set()

    def run():
        try:
            start_server(_config(port=0, cache_path=tmp_path / "cache.db"))
        except Exception as e:
            errors.append(e)
            ready.set()

    monkeypatch.setattr(ConnectionManager, "__init__", patched_init)
    monkeypatch.setattr(rpyc.utils.server, "ThreadedServer", CapturedServer)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert ready.wait(3)
        assert not errors
        assert failed_once.wait(2)
        with QmtClient.connect(
                "127.0.0.1", listeners[0].port,
                auth_key=_config()["auth_key"], timeout=2) as client:
            assert client.health().connected is False
            assert "market.get_daily_bars" in client.capabilities().operations
            maintenance.clear()
            deadline = time.monotonic() + 3
            while not client.health().connected and time.monotonic() < deadline:
                time.sleep(0.02)
            assert client.health().connected is True
            assert client.health().consecutive_failures == 0
            assert len(listeners) == 1
    finally:
        maintenance.clear()
        for listener in listeners:
            listener.close()
        thread.join(3)
        assert not thread.is_alive()
        assert not errors
