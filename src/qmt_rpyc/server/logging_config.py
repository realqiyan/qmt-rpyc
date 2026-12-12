import faulthandler
import logging
import os
import threading
from contextlib import ExitStack, contextmanager
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path


_PROCESS_LOGGING = threading.Lock()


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
        return
    try:
        stream = resources.enter_context((directory / "crash.log").open("a", encoding="utf-8"))
        stream.write("\n==== rpyc server start pid={} ====\n".format(os.getpid()))
        stream.flush()
        faulthandler.enable(file=stream, all_threads=True)
    except (OSError, ValueError, RuntimeError):
        logging.getLogger(__name__).warning("Cannot use crash.log, falling back to stderr", exc_info=True)
        faulthandler.enable()
    resources.callback(faulthandler.disable)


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
        _enable_crash_log(directory, resources)
        yield
