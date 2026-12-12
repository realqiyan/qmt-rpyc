"""Exercise the PowerShell bootstrap with real pip and a local package index."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import pytest


SHELLS = [name for name in ('powershell.exe', 'pwsh') if shutil.which(name)]
WHEEL = 'qmt_rpyc-1.2.3-py3-none-any.whl'
CORRUPT = b'incorrect wheel contents'


class PackageIndex(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        if self.path == '/simple/qmt-rpyc/':
            link = '<a href="/{}#sha256={}">{}</a>'.format(WHEEL, '0' * 64, WHEEL)
            body = link.encode('ascii')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == '/' + WHEEL:
            self.send_response(200)
            self.send_header('Content-Length', str(len(CORRUPT)))
            self.end_headers()
            if not self.server.slow:
                self.wfile.write(CORRUPT)
                return
            # Keep the socket active well past the total download deadline.
            for byte in CORRUPT:
                try:
                    self.wfile.write(bytes([byte]))
                except ConnectionError:
                    return  # The installer terminated pip.
                time.sleep(0.5)
        else:
            self.send_error(404)


@pytest.fixture
def index():
    with ThreadingHTTPServer(('127.0.0.1', 0), PackageIndex) as server:
        server.paths = []
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def run_migration(shell, tmp_path, index):
    source = Path('install.ps1').read_text(encoding='ascii')
    assert '$downloadTimeoutSeconds = 120' in source
    source = source.replace('https://pypi.org/simple', 'http://127.0.0.1:{}/simple'.format(index.server_port))
    source = source.replace("'py.exe', 'python.exe'", '$env:TEST_PYTHON')
    if os.name != 'nt':
        source = source.replace("'nul'", "'/dev/null'")
    if index.slow:
        source = source.replace('$downloadTimeoutSeconds = 120', '$downloadTimeoutSeconds = 3')
        source = source.replace('$downloadProgressSeconds = 10', '$downloadProgressSeconds = 1')
    (tmp_path / 'install.ps1').write_text(source, encoding='ascii')
    root = tmp_path / 'user data' / 'qmt-rpyc'
    old = root / 'venv' / 'Scripts' / 'qmt-rpyc-server.exe'
    old.parent.mkdir(parents=True)
    old.write_bytes(b'legacy')
    env = dict(os.environ, OS='Windows_NT', LOCALAPPDATA=str(root.parent), TEST_PYTHON=sys.executable,
               TEMP=str(tmp_path), TMP=str(tmp_path), TMPDIR=str(tmp_path), NO_PROXY='127.0.0.1',
               PIP_CONFIG_FILE='original', PIP_NO_INDEX='1')
    command = """
    $ErrorActionPreference = 'Stop'
    $before = $env:Path
    try { Get-Content -LiteralPath ./install.ps1 -Raw | Invoke-Expression }
    catch { Write-Output $_.Exception.Message }
    if ($before -cne $env:Path -or $env:PIP_CONFIG_FILE -ne 'original') { throw 'changed environment' }
    """
    result = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-Command', command],
                            cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=20, text=True, errors='replace')
    assert result.returncode == 0, result.stdout
    assert 'Migrating ' in result.stdout
    assert index.paths == ['/simple/qmt-rpyc/', '/' + WHEEL], result.stdout
    assert old.read_bytes() == b'legacy'
    assert not (root / 'manager').exists()
    assert not (root / 'installation.json').exists()
    assert not list(tmp_path.glob('qmt-rpyc-*'))
    return result.stdout


@pytest.mark.parametrize('shell', SHELLS)
def test_migration_enforces_total_download_timeout(shell, tmp_path, index):
    index.slow = True
    output = run_migration(shell, tmp_path, index)
    assert 'Waiting for pip download' in output
    assert 'pip download timed out after 3 s' in output


@pytest.mark.parametrize('shell', SHELLS)
def test_migration_rejects_corrupt_wheel_before_creating_manager(shell, tmp_path, index):
    index.slow = False
    output = run_migration(shell, tmp_path, index)
    assert 'pip download failed' in output
    assert hashlib.sha256(CORRUPT).hexdigest() in output
