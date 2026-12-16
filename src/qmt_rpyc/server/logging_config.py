import faulthandler
import logging
import os
import threading
from contextlib import ExitStack, contextmanager
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from qmt_rpyc.version import __version__


_PROCESS_LOGGING = threading.Lock()


def _log_timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class _ConsoleFilter(logging.Filter):
    def filter(self, record):
        if record.levelno >= logging.WARNING:
            return True
        if record.name != "qmt_rpyc.server.service":
            return True
        message = record.getMessage()
        return (
            message.startswith("Client connected")
            or message.startswith("Client ")
        )


def _enable_crash_log(directory, resources):
    if faulthandler.is_enabled():
        # Python cannot restore a previous handler's file descriptor.
        return None
    stream = None
    try:
        stream = resources.enter_context((directory / "crash.log").open("a", encoding="utf-8"))
        stream.write(
            "\n==== rpyc server start {} pid={} version={} ====\n".format(
                _log_timestamp(), os.getpid(), __version__
            )
        )
        stream.flush()
        faulthandler.enable(file=stream, all_threads=True)
    except (OSError, ValueError, RuntimeError):
        stream = None
        logging.getLogger(__name__).warning("Cannot use crash.log, falling back to stderr", exc_info=True)
        faulthandler.enable()
    resources.callback(faulthandler.disable)
    return stream


def _write_crash_exit(stream, error):
    if stream is None:
        return
    try:
        if error is None:
            line = "==== rpyc server stop {} pid={} ====\n".format(_log_timestamp(), os.getpid())
        else:
            line = "==== rpyc server exit {} pid={} error={}: {} ====\n".format(
                _log_timestamp(), os.getpid(), type(error).__name__, error
            )
        stream.write(line)
        stream.flush()
    except (OSError, ValueError):
        pass


@contextmanager
def server_logging(log_dir="logs", verbose=False, console=True):
    """Keep rotating logs and the crash stream open for this launch only."""
    root = logging.getLogger()
    directory = Path(log_dir)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    level = logging.DEBUG if verbose else logging.INFO

    with ExitStack() as resources:
        # Root handlers and faulthandler belong to the process, unlike the
        # listeners, which can still run independently via start_server().
        if not _PROCESS_LOGGING.acquire(blocking=False):
            raise RuntimeError("Server logging is already active in this process")
        resources.callback(_PROCESS_LOGGING.release)
        directory.mkdir(parents=True, exist_ok=True)

        def attach(handler):
            resources.callback(handler.close)
            handler.setFormatter(fmt)
            root.addHandler(handler)
            resources.callback(root.removeHandler, handler)

        resources.callback(root.setLevel, root.level)
        root.setLevel(level)
        attach(TimedRotatingFileHandler(
            directory / "rpyc_server.log", when="midnight", backupCount=7, encoding="utf-8"))
        if console:
            handler = logging.StreamHandler()
            handler.setLevel(level)
            if not verbose:
                handler.addFilter(_ConsoleFilter())
            attach(handler)
        crash_stream = _enable_crash_log(directory, resources)
        error = None
        try:
            yield
        except BaseException as exc:
            error = exc
            raise
        finally:
            _write_crash_exit(crash_stream, error)
