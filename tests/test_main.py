import ssl
import threading

import pytest

from qmt_rpyc.server.config import validate_config
from qmt_rpyc.server.main import start_server


def _config(**overrides):
    config = {
        "host": "127.0.0.1",
        "port": 18812,
        "auth_key": "secret-key-123456",
        "allow_insecure": False,
        "adapter": "bigqmt",
        "bigqmt_pipe": "qmt_rpyc_bridge_v1",
        "bigqmt_timeout": 30,
        "qmt_account_id": "",
        "heartbeat_interval": 30,
        "heartbeat_timeout": 5,
        "heartbeat_max_failures": 3,
        "reconnect_max_attempts": 0,
        "log_dir": "logs",
        "tls_keyfile": None,
        "tls_certfile": None,
        "tls_ca_certs": None,
    }
    config.update(overrides)
    return config


def test_config_requires_nonempty_auth_unless_explicitly_insecure():
    with pytest.raises(ValueError, match="QMT_RPYC_AUTH_KEY"):
        validate_config(_config(auth_key=None))

    validate_config(_config(auth_key=None, allow_insecure=True))
    validate_config(_config(auth_key="short"))

    with pytest.raises(ValueError, match="must be non-empty"):
        validate_config(_config(auth_key=""))


def test_config_requires_complete_tls_pair():
    with pytest.raises(ValueError, match="configured together"):
        validate_config(_config(tls_keyfile="server.key"))


@pytest.mark.parametrize('debug_enabled', [False, True])
def test_bigqmt_starts_and_serves_offline_health(monkeypatch, tmp_path, debug_enabled):
    from qmt_rpyc.adapters.bigqmt.connection import ConnectionManager
    import rpyc.utils.server
    from qmt_rpyc.transport.codec import loads, dumps
    from qmt_rpyc.contracts.operations import CONTRACT_HASH

    monkeypatch.setattr(ConnectionManager, 'start', lambda self: None)

    class Server:
        def __init__(self, service, **kwargs):
            self.service = service
        def close(self): pass
        def start(self):
            service = self.service()
            negotiated = loads(service.exposed_negotiate(CONTRACT_HASH))
            assert negotiated['capabilities']['operations']['trading.submit_order']['available']
            response = loads(service.exposed_call(dumps(dict(contract_version=10,
                request_id='test', operation='system.get_health', payload={}))))
            assert not response['data']['connected']
            diagnostic = loads(service.exposed_debug(dumps(dict(action='call', target='bridge.cache_info'))))
            assert (diagnostic['status'] == 'ok') == debug_enabled

    monkeypatch.setattr(rpyc.utils.server, 'ThreadedServer', Server)
    assert start_server(_config(cache_path=tmp_path / 'cache.db', auth_key=None,
                               allow_insecure=True, debug=debug_enabled)) == 0


def test_server_serves_health_and_discovery_during_blocked_bridge_probe(monkeypatch, tmp_path):
    from qmt_rpyc.adapters.bigqmt.connection import ConnectionManager
    import rpyc.utils.server

    entered = threading.Event()
    release = threading.Event()
    calls = []

    def blocked_probe(self):
        entered.set()
        assert release.wait(2)
        return False

    class FakeServer:
        def __init__(self, service, **kwargs):
            self.service = service
            calls.append("listener created")
            assert not entered.is_set()

        def start(self):
            try:
                assert entered.wait(1)
                service = self.service()
                from qmt_rpyc.transport.codec import loads, dumps
                from qmt_rpyc.contracts.operations import CONTRACT_HASH
                negotiated = loads(service.exposed_negotiate(CONTRACT_HASH))
                health = loads(service.exposed_call(dumps(dict(contract_version=10, request_id="test", operation="system.get_health", payload={}))))["data"]
                assert health["connected"] is False
                assert "market.get_ticks" in negotiated["capabilities"]["operations"]
                calls.append("rpc available")
            finally:
                release.set()

        def close(self):
            release.set()

    monkeypatch.setattr(ConnectionManager, "probe", blocked_probe)
    monkeypatch.setattr(rpyc.utils.server, "ThreadedServer", FakeServer)
    try:
        assert start_server(_config(cache_path=tmp_path / "cache.db", auth_key=None, allow_insecure=True)) == 0
        assert calls == ["listener created", "rpc available"]
    finally:
        release.set()


def test_provider_setup_error_fails_before_listener_or_background_attempt(monkeypatch, tmp_path):
    import qmt_rpyc.adapters.bigqmt.factory as adapters
    from qmt_rpyc.adapters.bigqmt.connection import ConnectionManager
    import rpyc.utils.server

    def broken_factory(*args):
        raise RuntimeError("broken adapter")

    def unexpected(*args, **kwargs):
        pytest.fail("listener/connection must not start when provider setup fails")

    monkeypatch.setattr(adapters, "create_providers", broken_factory)
    monkeypatch.setattr(ConnectionManager, "start", unexpected)
    monkeypatch.setattr(rpyc.utils.server, "ThreadedServer", unexpected)
    with pytest.raises(RuntimeError, match="broken adapter"):
        start_server(_config(cache_path=tmp_path / "cache.db"))


def test_tls_wraps_per_connection_in_authenticator_and_cleanup_order(monkeypatch, tmp_path):
    import qmt_rpyc.adapters.bigqmt.connection as connection
    import qmt_rpyc.server.downloads as download_manager
    import rpyc.utils.server
    from rpyc.utils.authenticators import AuthenticationError

    calls = []

    class FakeConnectionManager:
        def __init__(self, **kwargs):
            from types import SimpleNamespace
            self.is_connected = False
            self.transport = SimpleNamespace()

        def start(self):
            calls.append("cm.start")
            self.is_connected = True
            return True

        def stop(self):
            calls.append("cm.stop")

        def get_health_status(self):
            return {"connection_state": "connected", "consecutive_failures": 0,
                    "next_retry_at": None, "last_connection_error": ""}

    class FakeDownloadManager:
        def __init__(self, max_workers):
            pass

        def shutdown(self):
            calls.append("dm.shutdown")

    class FakeClientSocket:
        def __init__(self):
            self.timeout = None
            self.closed = False

        def gettimeout(self):
            return self.timeout

        def settimeout(self, value):
            self.timeout = value
            calls.append(("settimeout", value))

        def close(self):
            self.closed = True

    class FakeContext:
        def __init__(self, protocol):
            calls.append(("context", protocol))
            self.fail_next = False

        def load_cert_chain(self, certfile, keyfile):
            calls.append(("certs", certfile, keyfile))

        def wrap_socket(self, sock, server_side):
            calls.append(("wrap", server_side))
            if self.fail_next:
                raise ssl.SSLError("bad handshake")
            return sock

    captured = {}

    class FakeServer:
        def __init__(self, *args, **kwargs):
            # Listener socket must remain plain TCP; TLS runs per accepted connection in authenticator.
            assert "listener" not in kwargs
            captured["authenticator"] = kwargs["authenticator"]

        def start(self):
            calls.append("server.start")

        def close(self):
            calls.append("server.close")

    monkeypatch.setattr(connection, "ConnectionManager", FakeConnectionManager)
    monkeypatch.setattr(download_manager, "DownloadTaskManager", FakeDownloadManager)
    monkeypatch.setattr(rpyc.utils.server, "ThreadedServer", FakeServer)
    ctx_holder = []

    def make_ctx(protocol):
        ctx = FakeContext(protocol)
        ctx_holder.append(ctx)
        return ctx

    monkeypatch.setattr(ssl, "SSLContext", make_ctx)

    start_server(
        _config(cache_path=tmp_path / "cache.db", auth_key=None, allow_insecure=True),
        tls={"keyfile": "server.key", "certfile": "server.crt"},
    )

    assert ("context", ssl.PROTOCOL_TLS_SERVER) in calls
    assert ("certs", "server.crt", "server.key") in calls
    # Per-connection handshake works and isolates SSLError into AuthenticationError.
    sock = FakeClientSocket()
    wrapped, creds = captured["authenticator"](sock)
    assert wrapped is sock and creds == {"tls": True}
    assert ("wrap", True) in calls
    ctx_holder[0].fail_next = True
    with pytest.raises(AuthenticationError, match="TLS handshake failed"):
        captured["authenticator"](FakeClientSocket())
    assert calls.index("server.close") < calls.index("dm.shutdown")
    assert calls.index("dm.shutdown") < calls.index("cm.stop")
