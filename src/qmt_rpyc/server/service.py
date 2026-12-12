"""Authenticated JSON RPC entry point."""
import logging
import threading
from contextlib import nullcontext

import rpyc

from qmt_rpyc.contracts.errors import QmtAuthError
from qmt_rpyc.contracts.operations import CONTRACT_HASH

from .dispatch import Dispatcher
from .draining import DrainingError
from .managed_protocol import ManagedConnection

logger = logging.getLogger(__name__)


def build_service(providers, downloads, health, *, require_auth, gate=None, debug_handler=None):
    """Bind the service class RPyC instantiates for each connection to one listener."""
    clients = 0
    lock = threading.Lock()

    def active_clients():
        with lock:
            return clients

    class XtquantService(rpyc.Service):
        _protocol = ManagedConnection
        _require_auth = require_auth
        _debug_handler = debug_handler
        _request_gate = gate
        _dispatcher = Dispatcher(providers, downloads, health, active_clients, gate=gate)

        @classmethod
        def get_service_name(cls):
            return 'qmt'

        def __init__(self):
            self._authenticated = False
            self._negotiated = False
            self._peer = None

        def on_connect(self, conn):
            nonlocal clients
            credentials = conn._config.get("credentials") or {}
            self._authenticated = (
                not type(self)._require_auth
                or credentials.get("authenticated") is True
            )
            try:
                self._peer = conn._channel.stream.sock.getpeername()
            except Exception:
                self._peer = ("unknown", 0)
            with lock:
                clients += 1
            logger.info("Client connected from %s", self._peer)

        def on_disconnect(self, conn):
            nonlocal clients
            logger.info("Client %s disconnected", self._peer)
            with lock:
                clients = max(0, clients - 1)

        def _require_authed(self):
            if type(self)._require_auth and not self._authenticated:
                raise QmtAuthError("not authenticated")

        def exposed_negotiate(self, contract_hash):
            self._require_authed()
            self._negotiated = type(contract_hash) is str and contract_hash == CONTRACT_HASH
            return type(self)._dispatcher.negotiate(contract_hash)

        def exposed_call(self, payload):
            self._require_authed()
            dispatcher = type(self)._dispatcher
            if not self._negotiated:
                return dispatcher.error('', '', 'CONTRACT_MISMATCH', 'negotiate before invoking operations',
                                        'pre_execution', 'not_executed')
            return dispatcher.call(payload)

        def exposed_debug(self, payload):
            self._require_authed()
            if type(self)._debug_handler is None:
                from qmt_rpyc.transport.codec import dumps
                return dumps({'status': 'error', 'error': {
                    'type': 'DEBUG_DISABLED', 'message': 'set QMT_RPYC_DEBUG=1 on the server and restart',
                    'phase': 'pre_execution', 'outcome': 'not_executed'}})
            gate = type(self)._request_gate
            try:
                with gate.admit() if gate else nullcontext():
                    return type(self)._debug_handler(payload)
            except DrainingError as exc:
                from qmt_rpyc.transport.codec import dumps
                return dumps({'status': 'error', 'error': {
                    'type': 'SERVER_DRAINING', 'message': str(exc),
                    'phase': 'pre_execution', 'outcome': 'not_executed'}})

    return XtquantService
