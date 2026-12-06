import logging
import os
from logging.handlers import TimedRotatingFileHandler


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


def setup_logging(log_dir="logs", verbose=False, console=True):
    root = logging.getLogger()
    for handler in root.handlers:
        if getattr(handler, "_qmt_rpyc_handler", False):
            return

    os.makedirs(log_dir, exist_ok=True)
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    file_handler = TimedRotatingFileHandler(
        os.path.join(log_dir, "rpyc_server.log"),
        when="midnight", backupCount=7, encoding="utf-8")
    file_handler.setFormatter(fmt)

    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    file_handler._qmt_rpyc_handler = True
    root.addHandler(file_handler)

    if console:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        console_handler.setFormatter(fmt)
        if not verbose:
            console_handler.addFilter(_ConsoleFilter())
        console_handler._qmt_rpyc_handler = True
        root.addHandler(console_handler)
