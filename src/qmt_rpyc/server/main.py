"""Compose providers and run the authenticated RPC server."""
import logging
import os
import socket
import sys
from contextlib import ExitStack
from pathlib import Path

from qmt_rpyc.adapters.bigqmt.transport import DEFAULT_REQUEST_TIMEOUT
from qmt_rpyc.adapters.bigqmt.winpipe import DEFAULT_PIPE
from qmt_rpyc.adapters.registry import DEFAULT_ADAPTER, select_adapter
from qmt_rpyc.server.config import (
    default_server_dir,
    batch_workers,
    load_config,
    valid_auth_key,
    validate_config,
)
from qmt_rpyc.server.logging_config import server_logging
from qmt_rpyc.server.managed_protocol import TLSThreadedServer
from qmt_rpyc.server.redaction import mask_account
from qmt_rpyc.version import __version__
from qmt_rpyc.contracts.operations import CONTRACT_VERSION

logger = logging.getLogger(__name__)
_TLS_HANDSHAKE_TIMEOUT = 5.0


def _make_tls_authenticator(context, inner=None, timeout=_TLS_HANDSHAKE_TIMEOUT):
    """Perform TLS handshake per accepted connection in the worker thread."""
    import ssl
    from rpyc.utils.authenticators import AuthenticationError

    def authenticate(sock):
        previous_timeout = sock.gettimeout()
        sock.settimeout(timeout)
        tls_sock = None
        try:
            tls_sock = context.wrap_socket(sock, server_side=True)
        except (ssl.SSLError, OSError, socket.timeout) as exc:
            raise AuthenticationError("TLS handshake failed: {}".format(exc)) from exc
        try:
            tls_sock.settimeout(previous_timeout)
            if inner is not None:
                return inner(tls_sock)
            return tls_sock, {"tls": True}
        except Exception:
            try:
                tls_sock.close()
            except OSError:
                pass
            raise

    return authenticate


def _print_startup_info(cfg, cm):
    """Print a one-shot startup summary to stdout. No sensitive fields."""
    host = cfg["host"]
    port = cfg["port"]
    auth = "on" if cfg["auth_key"] else "off"
    tls = "on" if cfg.get("tls_keyfile") and cfg.get("tls_certfile") else "off"
    health = cm.get_health_status()
    qmt = health["connection_state"]
    account = mask_account(cfg.get("qmt_account_id", ""))

    lines = [
        "=" * 56,
        "  qmt-rpyc server",
        "=" * 56,
        "  Version  : {}".format(__version__),
        "  Contract : {}".format(CONTRACT_VERSION),
        "  Python   : {}".format(sys.executable),
        "  Package  : {}".format(Path(__file__).resolve().parents[1]),
        "  Adapter  : {}".format(cfg.get("adapter", DEFAULT_ADAPTER)),
        "  Listen   : {}:{}".format(host, port),
        "  Auth     : {}".format(auth),
        "  TLS      : {}".format(tls),
        "  SDK debug: {}".format("on" if cfg.get("debug", False) else "off"),
        "  QMT      : {}".format(qmt),
        "  Failures : {}".format(health["consecutive_failures"]),
        "  Retry at : {}".format(health["next_retry_at"] or "(none)"),
        "  Error    : {}".format(health["last_connection_error"] or "(none)"),
        "  Account  : {}".format(account),
        "  Log dir  : {}".format(cfg.get("log_dir", "logs")),
        "=" * 56,
    ]
    if cfg.get("adapter", DEFAULT_ADAPTER) == 'bigqmt':
        from qmt_rpyc.adapters.bigqmt.bridge_queue import BRIDGE_VERSION
        lines.insert(5, "  Bridge   : {}".format(BRIDGE_VERSION))
    for line in lines:
        print(line)


def start_server(cfg, tls=None, runtime=None):
    validate_config(cfg)
    logger.info("Starting qmt-rpyc server %s (pid=%d)", __version__, os.getpid())
    cfg = dict(cfg)
    if not valid_auth_key(cfg.get("auth_key")):
        cfg["auth_key"] = None
    workers = batch_workers(cfg)
    host = cfg["host"]
    port = cfg["port"]
    auth_key = cfg["auth_key"]

    from rpyc.utils.server import ThreadedServer

    adapter = select_adapter(cfg.get("adapter", DEFAULT_ADAPTER))
    ConnectionManager = adapter.connection_type()
    from qmt_rpyc.server.auth_limiter import AuthRateLimiter
    from qmt_rpyc.server.downloads import DownloadTaskManager
    from qmt_rpyc.server.service import build_service
    from qmt_rpyc.transport.auth import make_server_authenticator

    config = {
        "allow_public_attrs": False,
        "allow_pickle": False,
        "sync_request_timeout": 300,
    }

    resources = ExitStack()
    interrupted = False
    try:
        cm = ConnectionManager(
            account_id=cfg.get("qmt_account_id", ""),
            heartbeat_interval=cfg["heartbeat_interval"],
            heartbeat_timeout=cfg["heartbeat_timeout"],
            heartbeat_max_failures=cfg["heartbeat_max_failures"],
            reconnect_max_attempts=cfg["reconnect_max_attempts"],
            pipe_name=cfg.get('bigqmt_pipe', DEFAULT_PIPE),
            request_timeout=cfg.get('bigqmt_timeout', DEFAULT_REQUEST_TIMEOUT),
        )
        resources.callback(cm.stop)
        from qmt_rpyc.storage.policy import StorageConfig
        from qmt_rpyc.storage.repository import Repository
        from qmt_rpyc.storage.providers import decorate
        from qmt_rpyc.storage.stats import CacheStats
        storage_config = StorageConfig.from_config(cfg, default_server_dir())
        repository = Repository(storage_config.path, storage_config.source_scope, storage_config.busy_timeout)
        resources.callback(repository.close)
        dm = DownloadTaskManager(max_workers=2)
        resources.callback(dm.shutdown)
        source = adapter.create_providers(cm, workers)
        debug_enabled = cfg.get('debug', False)
        stats = CacheStats() if debug_enabled and auth_key is not None else None
        providers = decorate(
            source, repository, storage_config.policies, workers=workers,
            evidence=adapter.coverage(source.market), stats=stats,
        )

        def health():
            result = dict(cm.get_health_status())
            result['persistent_data'] = repository.health()
            return result

        cache_stats = (lambda: stats.snapshot(repository)) if stats is not None else None
        service = build_service(
            providers, dm, health,
            require_auth=auth_key is not None,
            gate=runtime.gate if runtime else None,
            debug_handler=adapter.create_debug(cm, cache_stats=cache_stats) if debug_enabled else None,
        )

        authenticator = (
            make_server_authenticator(auth_key, AuthRateLimiter())
            if auth_key is not None else None
        )

        if tls:
            import ssl
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(
                certfile=tls["certfile"],
                keyfile=tls["keyfile"],
            )
            if tls.get("ca_certs"):
                context.load_verify_locations(cafile=tls["ca_certs"])
                context.verify_mode = ssl.CERT_REQUIRED
            authenticator = _make_tls_authenticator(context, authenticator)

        listener = TLSThreadedServer if tls else ThreadedServer
        server = listener(
            service, hostname=host, port=port,
            protocol_config=config, authenticator=authenticator)
        resources.callback(server.close)

        if runtime is not None:
            runtime.attach(server, dm, cm)
        cm.start()
        _print_startup_info(cfg, cm)
        logger.info(
            "Starting RPyC server on %s:%d (adapter=%s, auth=%s, tls=%s, debug=%s)",
            host,
            port,
            cfg.get("adapter", DEFAULT_ADAPTER),
            "on" if auth_key else "off",
            "on" if tls else "off",
            "on" if cfg.get("debug", False) else "off",
        )
        server.start()
    except KeyboardInterrupt:
        interrupted = True
        print("Server shutting down...")
        logger.info("Shutting down...")
    except Exception:
        logger.exception("Server terminated with unhandled error")
        raise
    finally:
        resources.close()
        print("Server stopped.")
        logger.info("Server stopped")
    return 130 if interrupted else 0


def main(config_path=None, verbose=False, runtime=None):
    cfg = load_config(config_path)
    validate_config(cfg)
    console = True if runtime is None else getattr(runtime, "foreground", True)

    tls = None
    if cfg["tls_keyfile"] and cfg["tls_certfile"]:
        tls = {
            "keyfile": cfg["tls_keyfile"],
            "certfile": cfg["tls_certfile"],
            "ca_certs": cfg["tls_ca_certs"],
        }

    with server_logging(cfg["log_dir"], verbose=verbose, console=console):
        if runtime is None:
            return start_server(cfg, tls)
        return start_server(cfg, tls, runtime=runtime)


if __name__ == "__main__":
    sys.exit(main())
