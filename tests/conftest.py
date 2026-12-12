import os
from pathlib import Path
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))


@pytest.fixture
def local_runtime(tmp_path, monkeypatch):
    """Keep parent and spawned process locks, state and logs in this test's home."""
    from qmt_rpyc import processes

    # On macOS platformdirs can use HOME/Library even when XDG_STATE_HOME is set.
    for name in ('HOME', 'XDG_STATE_HOME', 'LOCALAPPDATA'):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv('PYTHONPATH', str(Path(ROOT) / 'src'))
    directory = processes.runtime_dir()
    assert directory.resolve().is_relative_to(tmp_path.resolve())
    return directory
