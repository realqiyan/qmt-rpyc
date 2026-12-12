"""The process launcher borrows the host logger for one invocation."""
import faulthandler
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qmt_rpyc.server import main as entry
from tests.test_main import _config


def test_each_launch_uses_its_own_log_and_restores_the_host_on_error(tmp_path, monkeypatch):
    root = logging.getLogger()
    before, level = tuple(root.handlers), root.level
    files = []
    monkeypatch.setattr(faulthandler, "is_enabled", lambda: False)
    monkeypatch.setattr(faulthandler, "enable", lambda file, all_threads: files.append(file))
    monkeypatch.setattr(faulthandler, "disable", Mock())
    monkeypatch.setattr(entry, "load_config", lambda path: _config(log_dir=str(path)))

    def run(cfg, tls, runtime):
        assert len(root.handlers) == len(before) + 1
        assert not files[-1].closed
        root.info("record for %s", cfg["log_dir"])
        root.debug("verbose details")
        if cfg["log_dir"].endswith("first"):
            raise ValueError("startup error")
        return 0

    monkeypatch.setattr(entry, "start_server", run)
    background = SimpleNamespace(foreground=False)
    with pytest.raises(ValueError, match="startup error"):
        entry.main(tmp_path / "first", runtime=background)
    assert entry.main(tmp_path / "second", verbose=True, runtime=background) == 0
    assert tuple(root.handlers) == before
    assert root.level == level
    assert len(files) == faulthandler.disable.call_count == 2
    assert all(file.closed for file in files)
    first = (tmp_path / "first" / "rpyc_server.log").read_text(encoding="utf-8")
    second = (tmp_path / "second" / "rpyc_server.log").read_text(encoding="utf-8")
    assert "first" in first and "second" not in first and "verbose details" not in first
    assert "second" in second and "first" not in second and "verbose details" in second


def test_existing_crash_handler_belongs_to_the_host(tmp_path, monkeypatch):
    monkeypatch.setattr(faulthandler, "is_enabled", lambda: True)
    monkeypatch.setattr(faulthandler, "enable", Mock())
    monkeypatch.setattr(faulthandler, "disable", Mock())
    monkeypatch.setattr(entry, "load_config", lambda path: _config(log_dir=str(path)))
    monkeypatch.setattr(entry, "start_server", Mock(return_value=0))
    assert entry.main(tmp_path) == 0
    faulthandler.enable.assert_not_called()
    faulthandler.disable.assert_not_called()


def test_unavailable_crash_log_keeps_stderr_until_exit(tmp_path, monkeypatch):
    (tmp_path / "crash.log").mkdir()
    monkeypatch.setattr(faulthandler, "is_enabled", lambda: False)
    monkeypatch.setattr(faulthandler, "enable", Mock())
    monkeypatch.setattr(faulthandler, "disable", Mock())
    with entry.server_logging(tmp_path, console=False):
        faulthandler.enable.assert_called_once_with()
        faulthandler.disable.assert_not_called()
    faulthandler.disable.assert_called_once_with()


def test_overlapping_launch_cannot_mix_process_logs(tmp_path):
    root = logging.getLogger()
    before = tuple(root.handlers), root.level
    with entry.server_logging(tmp_path / "active", console=False):
        with pytest.raises(RuntimeError, match="already active"):
            with entry.server_logging(tmp_path / "second", verbose=True, console=False):
                pytest.fail("overlap must fail before attaching handlers")
        root.info("first server only")
    assert (tuple(root.handlers), root.level) == before
    assert not (tmp_path / "second" / "rpyc_server.log").exists()
    with entry.server_logging(tmp_path / "second", console=False):
        root.info("second server only")
    assert "first server only" not in (tmp_path / "second" / "rpyc_server.log").read_text(encoding="utf-8")
