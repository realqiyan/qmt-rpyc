"""Raw debug inspection/calls are opt-in and separate from business contracts."""
from types import SimpleNamespace

import pytest

from qmt_rpyc.adapters.bigqmt.debug import DebugGateway
from qmt_rpyc.client.debug import DebugClient, DebugError
from qmt_rpyc.contracts.errors import QmtAuthError
from qmt_rpyc.transport.codec import dumps, loads
from tests.fixtures import service
from tests.test_integration import mock_server


@pytest.fixture
def debug(service, monkeypatch):
    handler = DebugGateway(service._connection_mgr)
    monkeypatch.setattr(type(service), '_debug_handler', handler)
    client = DebugClient(SimpleNamespace(root=SimpleNamespace(debug=service.exposed_debug)))
    return client, handler


def test_disabled_by_default_before_parsing_or_bridge_execution(service):
    result = loads(service.exposed_debug('not JSON'))
    assert result['error']['type'] == 'DEBUG_DISABLED'
    assert result['error']['outcome'] == 'not_executed'


def test_authentication_is_required_even_when_debug_enabled(debug, service, monkeypatch):
    monkeypatch.setattr(type(service), '_require_auth', True)
    with pytest.raises(QmtAuthError):
        service.exposed_debug(dumps({'action': 'describe'}))


def test_describe_and_call_bigqmt_debug_surface(debug):
    client, _ = debug
    surface = client.describe()
    assert 'bridge_targets' in surface
    info = client.call('bridge.cache_info')
    assert isinstance(info, dict)


def test_transport_failure_is_unknown_and_never_retried():
    calls = []
    def broken(payload):
        calls.append(payload)
        raise EOFError('lost')
    client = DebugClient(SimpleNamespace(root=SimpleNamespace(debug=broken)))
    with pytest.raises(DebugError) as caught:
        client.call('bridge.cache_info')
    assert caught.value.outcome == 'unknown' and len(calls) == 1


def test_real_rpc_debug_does_not_require_business_negotiation(mock_server, service, monkeypatch):
    monkeypatch.setattr(type(service), '_debug_handler', DebugGateway(service._connection_mgr))
    monkeypatch.setattr(service._dispatcher, 'negotiate', lambda *a: pytest.fail('business negotiation'))
    with DebugClient.connect('127.0.0.1', port=mock_server.port) as client:
        info = client.call('bridge.cache_info')
        assert isinstance(info, dict)


def test_debug_cli_uses_raw_client_and_json_arguments(monkeypatch, capsys):
    from contextlib import contextmanager
    from qmt_rpyc.cli import client as cli
    calls = []

    @contextmanager
    def connect(*args, **kwargs):
        yield SimpleNamespace(call=lambda *a: calls.append(a) or {'Raw': 1})

    monkeypatch.setattr(cli.DebugClient, 'connect_profile', connect)
    assert cli.main(['debug', 'call', 'context.example', '--args', '["A"]', '--kwargs', '{"flag":true}']) == 0
    assert loads(capsys.readouterr().out) == {'Raw': 1}
    assert calls == [('context.example', ['A'], {'flag': True})]


def test_config_debug_switch_is_explicit_and_validated(monkeypatch, tmp_path):
    from qmt_rpyc.server.config import load_config
    monkeypatch.delenv('QMT_RPYC_DEBUG', raising=False)
    assert not load_config(tmp_path / 'absent.env')['debug']
    monkeypatch.setenv('QMT_RPYC_DEBUG', '1')
    assert load_config(tmp_path / 'absent.env')['debug']
    monkeypatch.setenv('QMT_RPYC_DEBUG', 'typo')
    with pytest.raises(ValueError, match='boolean'):
        load_config(tmp_path / 'absent.env')


def test_debug_handler_is_wired_only_by_explicit_startup_config(monkeypatch, tmp_path):
    import rpyc.utils.server
    from qmt_rpyc.adapters.bigqmt.connection import ConnectionManager
    from qmt_rpyc.server.main import start_server
    from tests.test_main import _config

    monkeypatch.setattr(ConnectionManager, 'start', lambda self: None)
    enabled = []

    class Server:
        def __init__(self, service, **kwargs):
            self.service = service
        def start(self):
            svc = self.service()
            result = loads(svc.exposed_debug(dumps({'action': 'call', 'target': 'bridge.cache_info'})))
            enabled.append(result['status'] == 'ok')
        def close(self):
            pass

    monkeypatch.setattr(rpyc.utils.server, 'ThreadedServer', Server)
    start_server(_config(cache_path=tmp_path / "cache.db", auth_key=None, allow_insecure=True, debug=True))
    start_server(_config(cache_path=tmp_path / "cache.db", auth_key=None, allow_insecure=True, debug=False))
    assert enabled == [True, False]


def test_debug_cli_trader_mutation_requires_existing_confirmation_flag(monkeypatch, capsys):
    from qmt_rpyc.cli import client as cli
    monkeypatch.setattr(cli.DebugClient, 'connect_profile', lambda *a, **kw: pytest.fail('must not connect'))
    assert cli.main(['debug', 'call', 'trader.order_stock']) == cli.EXIT_CONFIRMATION
    assert loads(capsys.readouterr().err)['status'] == 'confirmation_required'
