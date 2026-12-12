"""First-install bootstrap refuses to overwrite an existing managed install."""
import os
import shutil
from pathlib import Path
import subprocess

import pytest


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows cmd')
def test_installer_redirects_existing_install_to_update(tmp_path):
    managed = tmp_path / 'qmt-rpyc' / 'venv' / 'Scripts'
    managed.mkdir(parents=True)
    (managed / 'qmt-rpyc-server.exe').write_bytes(b'existing installation')
    installer = Path(__file__).parents[1] / 'install-server.bat'
    result = subprocess.run(['cmd.exe', '/d', '/c', str(installer)],
                            env={**os.environ, 'LOCALAPPDATA': str(tmp_path)},
                            capture_output=True, timeout=10)
    assert result.returncode == 1
    assert b'--migrate' in result.stdout
    assert (managed / 'qmt-rpyc-server.exe').read_bytes() == b'existing installation'


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows cmd')
@pytest.mark.parametrize(("extra_wheel", "message"), [
    (False, b'does not match'),
    (True, b'Multiple qmt-rpyc wheels'),
])
def test_installer_rejects_invalid_bundle_before_creating_environment(tmp_path, extra_wheel, message):
    from qmt_rpyc.version import __version__

    installer = tmp_path / 'install-server.bat'
    shutil.copyfile(Path(__file__).parents[1] / installer.name, installer)
    (tmp_path / 'qmt_rpyc-0.0.0-py3-none-any.whl').touch()
    if extra_wheel:
        (tmp_path / f'qmt_rpyc-{__version__}-py3-none-any.whl').touch()
    result = subprocess.run(['cmd.exe', '/d', '/c', str(installer)],
                            env={**os.environ, 'LOCALAPPDATA': str(tmp_path)},
                            capture_output=True, timeout=10)
    assert result.returncode == 1
    assert message in result.stdout
    assert not (tmp_path / 'qmt-rpyc' / 'manager').exists()


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows cmd')
def test_installer_preserves_existing_release_selection(tmp_path):
    root = tmp_path / 'qmt-rpyc'
    root.mkdir()
    selection = root / 'installation.json'
    selection.write_text('existing')
    installer = Path(__file__).parents[1] / 'install-server.bat'
    result = subprocess.run(['cmd.exe', '/d', '/c', str(installer)],
                            env={**os.environ, 'LOCALAPPDATA': str(tmp_path)},
                            capture_output=True, timeout=10)
    assert result.returncode == 1
    assert b'bin\\qmt-rpyc-server.cmd" update' in result.stdout
    assert selection.read_text() == 'existing'
    assert not (root / 'manager').exists()
