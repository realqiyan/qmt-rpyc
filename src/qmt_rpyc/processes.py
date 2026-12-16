"""Per-environment local process control, independent of business RPC and SDKs."""
from contextlib import contextmanager, ExitStack
from datetime import datetime
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time

from platformdirs import user_state_dir

from qmt_rpyc.installation import require_active


class LockBusyError(RuntimeError):
    """Another process holds an OS lock in this environment."""


class FileLock:
    """An OS-owned lock; crashes release it without trusting a recorded PID."""
    def __init__(self, path):
        self.path = Path(path)
        self.file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.file = open(self.path, 'a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                if self.path.stat().st_size == 0:
                    self.file.write(b'0')
                    self.file.flush()
                self.file.seek(0)
            try:
                if os.name == 'nt':
                    msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                raise LockBusyError('Another process owns {}'.format(self.path)) from exc
        except BaseException:
            self.file.close()
            self.file = None
            raise
        return self

    def __exit__(self, *args):
        if self.file:
            self.file.close()
            self.file = None


def runtime_dir(prefix=None):
    identity = os.path.normcase(os.path.realpath(sys.prefix if prefix is None else prefix))
    key = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]
    local = os.environ.get('LOCALAPPDATA') if os.name == 'nt' else None
    base = Path(local) / 'qmt-rpyc' / 'state' if local else Path(user_state_dir('qmt-rpyc', appauthor=False))
    path = base / key
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != 'nt':
        path.chmod(0o700)
    return path


@contextmanager
def command_lock(prefix=None, *, action='management'):
    directory = runtime_dir(prefix)
    owner = directory / 'command.owner'
    with ExitStack() as stack:
        try:
            stack.enter_context(FileLock(directory / 'command.lock'))
        except LockBusyError as exc:
            try:
                detail = ' Last recorded operation: ' + owner.read_text(encoding='ascii').strip() + '.'
            except FileNotFoundError:
                detail = ''
            except (OSError, ValueError) as error:
                detail = ' Could not read command details: {}.'.format(error)
            raise LockBusyError('{}.{detail} Wait for the active management command to finish '
                                'before retrying. Leave the lock file in place.'.format(exc, detail=detail)) from exc
        if prefix is None:
            require_active()
        # Diagnostic only. The OS lock is still authoritative after a crash.
        owner.write_text('{} (PID {})'.format(action, os.getpid()), encoding='ascii')
        try:
            yield
        finally:
            try:
                owner.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).warning('Could not clear %s', owner, exc_info=True)


def instance_lock(prefix=None):
    return FileLock(runtime_dir(prefix) / 'instance.lock')


def running(prefix=None):
    try:
        with instance_lock(prefix):
            return False
    except LockBusyError:
        return True


STATE_IO_RETRY_ATTEMPTS = 40
STATE_IO_RETRY_DELAY = 0.05


def _log_timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _append_launch_marker(log, message):
    try:
        with log.open('ab') as output:
            output.write((message + '\n').encode('utf-8'))
            output.flush()
    except OSError:
        pass


def _retry_on_permission_error(operation):
    for attempt in range(STATE_IO_RETRY_ATTEMPTS):
        try:
            result = operation()
            if attempt > 0:
                logging.getLogger(__name__).warning(
                    'Recovered from transient PermissionError after %d attempt(s)', attempt
                )
            return result
        except PermissionError:
            if attempt + 1 >= STATE_IO_RETRY_ATTEMPTS:
                raise
            time.sleep(STATE_IO_RETRY_DELAY)


def read_state(prefix=None):
    path = runtime_dir(prefix) / 'process.json'
    try:
        return json.loads(_retry_on_permission_error(lambda: path.read_text(encoding='utf-8')))
    except FileNotFoundError:
        return {}


def write_state(value):
    path = runtime_dir() / 'process.json'
    temporary = path.with_name('process.{}.{}.tmp'.format(os.getpid(), secrets.token_hex(4)))
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            json.dump(value, output)
        _retry_on_permission_error(lambda: os.replace(str(temporary), str(path)))
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _receive(connection):
    with connection.makefile('rb') as stream:
        line = stream.readline(65537)
    if len(line) > 65536 or not line.endswith(b'\n'):
        raise ValueError('Invalid local control response')
    return json.loads(line)


def request(command, timeout=60, *, prefix=None):
    state = read_state(prefix)
    if not running(prefix):
        return {'status': 'stopped', 'rpc_ready': False}
    if 'port' not in state:
        raise RuntimeError('Server is starting; local control is not ready')
    with socket.create_connection(('127.0.0.1', state['port']), timeout=3) as conn:
        conn.settimeout(timeout + 10)
        payload = dict(token=state['token'], command=command, timeout=timeout)
        conn.sendall(json.dumps(payload).encode('utf-8') + b'\n')
        return _receive(conn)


def status():
    if not running():
        return {'status': 'stopped', 'rpc_ready': False}
    try:
        result = request('status', timeout=3)
        result['log'] = str(runtime_dir() / 'server.log')
        result['config'] = read_state().get('config')
        return result
    except (OSError, ValueError, RuntimeError) as exc:
        return {'status': 'running', 'rpc_ready': False,
                'control_error': str(exc), 'log': str(runtime_dir() / 'server.log')}


def stop(timeout=60, *, prefix=None):
    if not 0 < timeout <= 3600:
        raise ValueError("Stop timeout must be between 0 and 3600 seconds")
    if not running(prefix):
        return {'status': 'stopped', 'rpc_ready': False}
    response = request('stop', timeout, prefix=prefix)
    if response.get('status') != 'stopping':
        raise RuntimeError(response.get('message', 'Unable to stop server'))
    deadline = time.monotonic() + 15
    while running(prefix):
        if time.monotonic() >= deadline:
            raise RuntimeError('Requests drained but server cleanup has not exited; '
                               'installation cancelled. Inspect server.log and status.')
        time.sleep(.1)
    return {'status': 'stopped', 'rpc_ready': False}


def _rotate_launch_log(log):
    try:
        if log.exists() and log.stat().st_size > 5 * 1024 * 1024:
            os.replace(str(log), str(log.with_name('server.log.1')))
    except OSError:
        pass


def launch(config, verbose=False, timeout=30, environment=None):
    if running():
        raise RuntimeError('This Python environment already has a running server')
    config = str(Path(config).expanduser().resolve())
    command = [sys.executable] + (['-I'] if sys.flags.isolated else [])
    command.extend(['-m', 'qmt_rpyc.server.managed', '--config', config])
    if verbose:
        command.append('--verbose')
    if os.name == 'nt':
        # A detached venv launcher can give its interpreter a new visible
        # console. A windowless console is inherited through that redirector.
        options = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    else:
        options = {'start_new_session': True}
    log = runtime_dir() / 'server.log'
    _rotate_launch_log(log)
    # Windows venv python.exe may be a redirector whose PID differs from the
    # interpreter's. Correlate readiness with this launch, not the launcher PID.
    launch_id = secrets.token_hex(16)
    child_environment = dict(os.environ if environment is None else environment)
    child_environment['QMT_RPYC_LAUNCH_ID'] = launch_id
    with log.open('ab') as output:
        header = '\n==== launch {} launch_id={} config={} ====\n'.format(
            _log_timestamp(), launch_id, config
        )
        output.write(header.encode('utf-8'))
        output.flush()
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output,
                                 stderr=output, env=child_environment, **options)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if child.poll() is not None:
            _append_launch_marker(
                log,
                '==== launch failed {} launch_id={} exit_code={} ===='.format(
                    _log_timestamp(), launch_id, child.returncode
                ),
            )
            raise RuntimeError('Server exited during startup; inspect {}'.format(log))
        result = status()
        if result.get('rpc_ready') and result.get('launch_id') == launch_id:
            return result
        time.sleep(.1)
    _append_launch_marker(
        log,
        '==== launch timeout {} launch_id={} timeout={}s ===='.format(
            _log_timestamp(), launch_id, timeout
        ),
    )
    raise RuntimeError('Server startup not ready within {} seconds; process may still '
                       'be running. Use status/stop; inspect {}'.format(timeout, log))


class ControlServer:
    """Bounded JSON over loopback, authenticated by a private per-process token."""
    def __init__(self, handler, state):
        token = secrets.token_hex(32)

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(3)
                try:
                    value = _receive(self.request)
                    if not secrets.compare_digest(str(value.get('token', '')), token):
                        result = {'status': 'error', 'message': 'Invalid control token'}
                    else:
                        timeout = float(value.get('timeout', 60))
                        if not 0 < timeout <= 3600:
                            raise ValueError('Invalid timeout')
                        result = handler(value.get('command'), timeout)
                    self.request.sendall(json.dumps(result).encode('utf-8') + b'\n')
                except (OSError, ValueError, TypeError):
                    # Malformed/abandoned connections cannot affect server lifetime.
                    import logging
                    logging.getLogger(__name__).warning('Local control request failed', exc_info=True)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            block_on_close = False

        self.server = Server(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        write_state(dict(state, pid=os.getpid(), token=token,
                         port=self.server.server_address[1]))
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
