"""Server process owner and independent local management channel."""
import argparse
from contextlib import ExitStack, nullcontext
from datetime import datetime
import logging
import os
import sys
import threading

from qmt_rpyc import processes
from qmt_rpyc.installation import require_active
from qmt_rpyc.server.draining import RequestGate

logger = logging.getLogger(__name__)


def _timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Runtime:
    def __init__(self, foreground=False):
        self.launch_id = os.environ.pop('QMT_RPYC_LAUNCH_ID', None)
        self.foreground = foreground
        self.gate = RequestGate()
        self.server = None
        self.downloads = None
        self.connection = None
        self._stop_lock = threading.Lock()

    def attach(self, server, downloads, connection):
        self.server = server
        self.downloads = downloads
        self.connection = connection

    def handle(self, command, timeout):
        if command == 'status':
            closing = self.gate.drained
            ready = bool(self.server and self.server.active and self.gate.accepting)
            return dict(status='stopping' if closing else 'running',
                        pid=os.getpid(), rpc_ready=ready, launch_id=self.launch_id)
        if command != 'stop':
            return dict(status='error', message='Unknown local control command')
        if not self._stop_lock.acquire(blocking=False):
            return dict(status='error', message='Server is already stopping')
        try:
            if self.gate.drained:
                return dict(status='stopping')
            if not self.server or not self.server.active:
                return dict(status='error', message='Server is not ready for orderly stop; inspect server.log')
            logger.info("Local control requested graceful stop (timeout=%ss)", timeout)
            try:
                self.gate.drain(self.downloads, timeout)
            except (TimeoutError, RuntimeError) as exc:
                logger.warning("Graceful stop failed: %s", exc)
                return dict(status='error', message=str(exc) + '; new requests are accepted again')
            logger.info("Requests drained; closing RPC listener")
            try:
                threading.Thread(target=self.server.close, daemon=True).start()
            except RuntimeError:
                # Admission has already closed. Complete the stop even if a worker cannot start.
                self.server.close()
            return dict(status='stopping')
        finally:
            self._stop_lock.release()


def run(config, verbose=False, foreground=False):
    from qmt_rpyc.server.main import main
    try:
        with ExitStack() as stack:
            with processes.command_lock(action='start') if foreground else nullcontext():
                stack.enter_context(processes.instance_lock())
                require_active()
                runtime = Runtime(foreground=foreground)
                # Never persist secrets such as QMT_RPYC_AUTH_KEY to process.json.
                overrides = {key: value for key, value in os.environ.items()
                             if key.startswith(('QMT_', 'QMT_RPYC_'))
                             and key != 'QMT_RPYC_AUTH_KEY'}
                control = processes.ControlServer(runtime.handle, dict(
                    config=str(config), verbose=verbose, overrides=overrides))
            try:
                return main(config, verbose=verbose, runtime=runtime)
            finally:
                control.close()
    except Exception as exc:
        print(
            "==== managed server error {} pid={} {}: {} ====".format(
                _timestamp(), os.getpid(), type(exc).__name__, exc
            ),
            file=sys.stderr,
            flush=True,
        )
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()
    return run(args.config, args.verbose)


if __name__ == '__main__':
    sys.exit(main())
