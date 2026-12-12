"""Each listener owns its service instances and drains its own resources."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rpyc.utils import server as listeners

from qmt_rpyc.adapters.bigqmt.connection import ConnectionManager
from qmt_rpyc.contracts.errors import QmtAuthError
from qmt_rpyc.contracts.operations import CONTRACT_HASH, CONTRACT_VERSION
from qmt_rpyc.server.downloads import DownloadTaskManager
from qmt_rpyc.server.main import start_server
from qmt_rpyc.server.managed import Runtime
from qmt_rpyc.storage.repository import Repository
from qmt_rpyc.transport.codec import dumps, loads
from tests.test_main import _config


def _connected(service_type):
    service = service_type()
    service.on_connect(SimpleNamespace(_config={"credentials": {"authenticated": True}}))
    service.exposed_negotiate(CONTRACT_HASH)
    return service


def _active(service):
    payload = dumps(dict(contract_version=CONTRACT_VERSION, request_id="count",
                         operation="system.get_health", payload={}))
    return loads(service.exposed_call(payload))["data"]["active_clients"]


def test_second_listener_preserves_first_dispatcher_clients_auth_and_drain_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(ConnectionManager, "start", lambda self: None)
    first, second = Runtime(), Runtime()
    service_types = []

    class Listener:
        def __init__(self, service, *args, **kwargs):
            self.service = service
            service_types.append(service)

        def start(self):
            if len(service_types) == 1:
                self.session = _connected(self.service)
                assert _active(self.session) == 1
                start_server(_config(cache_path=tmp_path / "second.db", auth_key=None, allow_insecure=True),
                             runtime=second)
                assert _active(self.session) == 1
                assert self.service._request_gate is first.gate
                self.session.on_disconnect(None)
                return

            sessions = [_connected(self.service), _connected(self.service)]
            assert _active(sessions[0]) == 2
            assert _active(first.server.session) == 1
            assert self.service._request_gate is second.gate
            assert first.server.service._request_gate is first.gate
            with pytest.raises(QmtAuthError):
                first.server.service().exposed_negotiate(CONTRACT_HASH)
            second.gate.drain(None, 1)
            assert _active(first.server.session) == 1
            for session in sessions:
                session.on_disconnect(None)

        def close(self):
            pass

    monkeypatch.setattr(listeners, "ThreadedServer", Listener)
    assert start_server(_config(cache_path=tmp_path / "first.db"), runtime=first) == 0
    assert service_types[0] is not service_types[1]


@pytest.mark.parametrize("failure", ["listener", "downloads"])
def test_shutdown_attempts_all_cleanup_even_when_a_resource_raises(tmp_path, monkeypatch, failure):
    events = []

    def record(name):
        events.append(name)
        if name == failure:
            raise RuntimeError("injected shutdown error")

    listener = Mock()
    listener.close.side_effect = lambda: record("listener")
    monkeypatch.setattr(listeners, "ThreadedServer", Mock(return_value=listener))
    monkeypatch.setattr(ConnectionManager, "start", lambda self: None)
    monkeypatch.setattr(ConnectionManager, "stop", lambda self: record("bridge"))
    monkeypatch.setattr(DownloadTaskManager, "shutdown", lambda self: record("downloads"))
    close = Repository.close

    def close_repository(self):
        close(self)
        record("cache")

    monkeypatch.setattr(Repository, "close", close_repository)
    with pytest.raises(RuntimeError, match="injected shutdown error"):
        start_server(_config(cache_path=tmp_path / "cache.db"))
    assert events == ["listener", "downloads", "cache", "bridge"]


def test_stop_closes_the_authenticated_socket_after_tls_detaches_the_original(monkeypatch):
    import socket
    import threading

    import rpyc
    from qmt_rpyc.server import managed_protocol, main

    # wrap_socket transfers the native descriptor and leaves RPyC tracking a
    # detached original socket. Run the real accept/authenticate/close path.
    wrapped = []
    accepted = threading.Event()
    released = threading.Event()

    def wrap_socket(raw, server_side):
        assert server_side
        wrapped.append(socket.socket(fileno=raw.detach()))
        return wrapped[-1]

    def hold(self, sock, credentials):
        accepted.set()
        released.wait(3)

    monkeypatch.setattr(listeners.ThreadedServer, "_serve_client", hold)
    server = managed_protocol.TLSThreadedServer(
        rpyc.Service, hostname="127.0.0.1", port=0, auto_register=False,
        authenticator=main._make_tls_authenticator(SimpleNamespace(wrap_socket=wrap_socket)),
    )
    thread = threading.Thread(target=server.start, daemon=True)
    thread.start()
    try:
        with socket.create_connection(("127.0.0.1", server.port), timeout=2):
            assert accepted.wait(2)
            server.close()
            assert wrapped[0].fileno() == -1
    finally:
        released.set()
        server.close()
        for sock in wrapped:
            sock.close()
        thread.join(3)
    assert not thread.is_alive()
