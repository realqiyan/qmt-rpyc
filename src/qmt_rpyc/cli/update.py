"""Release selection, offline checks and in-place upgrades for ordinary installs."""
from datetime import datetime, timezone
from email.parser import BytesParser
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile

from packaging.version import Version

from qmt_rpyc import processes
from qmt_rpyc.installation import server_dir

PYPI = 'https://pypi.org/simple'
TESTPYPI = 'https://test.pypi.org/simple'
NETWORK_TIMEOUT_SECONDS = 120
PIP_PROCESS_TIMEOUT_SECONDS = 600


def add_arguments(parser):
    parser.add_argument('--pre', action='store_true', help='select prereleases from official TestPyPI')
    parser.add_argument('--version', dest='target_version', help='install this exact version, including downgrades')


def progress(args, message):
    if not getattr(args, 'compact', False) and sys.stderr.isatty():
        print(message, file=sys.stderr, flush=True)


def _pip(arguments, *, python=None):
    # A user's extra-index-url/find-links must not mix the two official sources.
    env = {key: value for key, value in os.environ.items() if not key.startswith('PIP_')}
    env.update(PIP_CONFIG_FILE=os.devnull, PYTHONIOENCODING='utf-8')
    env.pop('PYTHONPATH', None)
    result = subprocess.run(
        [str(python or sys.executable), '-m', 'pip', '--disable-pip-version-check', '--no-input',
         '--timeout', str(NETWORK_TIMEOUT_SECONDS), *arguments],
        env=env, capture_output=True, encoding='utf-8', errors='replace', timeout=PIP_PROCESS_TIMEOUT_SECONDS,
        cwd=processes.runtime_dir(),
    )
    if result.returncode:
        raise RuntimeError('pip failed:\n' + (result.stderr or result.stdout).strip())


def _installed():
    distribution = metadata.distribution('qmt-rpyc')
    direct = distribution.read_text('direct_url.json')
    if direct and json.loads(direct).get('dir_info', {}).get('editable'):
        raise RuntimeError('Editable installation: update the source with Git and rerun scripts/setup instead.')
    if any(Path(entry, 'qmt-rpyc.egg-link').exists() or
           Path(entry, 'qmt_rpyc.egg-link').exists() for entry in sys.path):
        raise RuntimeError('Editable installation: update the source with Git instead.')
    return Version(distribution.version)


def _wheel_version(path):
    with zipfile.ZipFile(path) as archive:
        names = [name for name in archive.namelist() if name.endswith('.dist-info/METADATA')]
        if len(names) != 1:
            raise RuntimeError('Invalid package wheel metadata')
        info = BytesParser().parsebytes(archive.read(names[0]))
    if info['Name'].lower().replace('_', '-') != 'qmt-rpyc':
        raise RuntimeError('Unexpected package in update wheel')
    return Version(info['Version'])


def download(args, directory):
    directory.mkdir(parents=True, exist_ok=True)
    target = Version(args.target_version) if args.target_version is not None else None
    pre = target.is_prerelease if target else args.pre
    source = TESTPYPI if pre else PYPI
    requirement = 'qmt-rpyc' + ('==' + str(target) if target else '')
    progress(args, 'Downloading {} from {} (network timeout: {} s) ...'.format(
        requirement, source, NETWORK_TIMEOUT_SECONDS))
    options = ['download', '--no-deps', '--only-binary=:all:', '--index-url', source,
               '--dest', str(directory), requirement]
    if pre:
        options.append('--pre')
    _pip(options)
    wheels = list(directory.glob('*.whl'))
    if len(wheels) != 1:
        raise RuntimeError('Expected exactly one qmt-rpyc wheel')
    selected = _wheel_version(wheels[0])
    if target and selected != target:
        raise RuntimeError('Downloaded version differs from requested version')
    return wheels[0], selected, source


def _verify(target, server, *, python=None):
    # Test the installed code in a fresh process, without requiring RPC or QMT.
    code = ('import importlib.metadata as m; '
            'from qmt_rpyc.version import __version__; '
            'print(m.version("qmt-rpyc"), __version__)')
    if server and target.major == 0 and target.minor >= 7:
        code += '''
import dotenv
from qmt_rpyc.contracts.operations import CONTRACT_VERSION
from qmt_rpyc.adapters.bigqmt.bridge_queue import BRIDGE_VERSION
if CONTRACT_VERSION != BRIDGE_VERSION or CONTRACT_VERSION != int(__version__.split('.')[1]):
    raise RuntimeError("Inconsistent contract and BigQMT bridge versions")
'''
    command = [str(python), '-I'] if python else [sys.executable]
    environment = dict(os.environ, PYTHONIOENCODING='utf-8')
    environment.pop('PYTHONPATH', None)
    options = dict(capture_output=True, encoding='utf-8', errors='replace',
                   cwd=processes.runtime_dir(), env=environment, timeout=30)
    result = subprocess.run([*command, '-c', code], **options)
    if result.returncode or result.stdout.split() != [str(target), str(target)]:
        raise RuntimeError('Installed version verification failed: ' + (result.stderr or result.stdout).strip())
    modules = ['qmt_rpyc.cli.client']
    if server:
        modules.append('qmt_rpyc.cli.server')
    for module in modules:
        for flag in ('--help', '--version'):
            result = subprocess.run([*command, '-m', module, flag], **options)
            if result.returncode:
                raise RuntimeError('{} {} failed: {}'.format(module, flag, result.stderr.strip()))


def shell_command(parts):
    if os.name == 'nt':
        # A quoted executable path in PowerShell needs the call operator.
        return '& ' + ' '.join("'" + str(part).replace("'", "''") + "'" for part in parts)
    return shlex.join([str(part) for part in parts])


def _steps(server, config):
    if not server:
        return ['Restart applications using qmt-rpyc to load the installed version.']
    return [shell_command([sys.executable, '-m', 'qmt_rpyc.cli.server', '--config', config, 'start'])]


def backup(config):
    if config and Path(config).exists():
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')
        shutil.copy2(config, str(config) + '.backup-' + stamp)


def perform(args, server=False, config=None):
    phase = 'preparation'
    stopped = False
    with processes.command_lock(action='update'):
        current = _installed()
        running = processes.running()
        state = processes.read_state() if running else {}
        server = server or running
        config = config or state.get('config')
        if server and not running and not config:
            config = str(server_dir() / 'config.env')
        if server and not config:
            raise RuntimeError('Server configuration is unknown; use qmt-rpyc-server --config PATH update')
        steps = _steps(server, config)
        recovery = []
        try:
            with tempfile.TemporaryDirectory(prefix='qmt-rpyc-update-') as directory:
                root = Path(directory)
                wheel, target, source = download(args, root / 'package')
                if target == current or (args.target_version is None and target < current):
                    return dict(status='unchanged', version=str(current), server_stopped=False)
                recovery_dir = processes.runtime_dir() / 'recovery'
                recovery = [
                    shell_command([sys.executable, '-m', 'pip', '--timeout', NETWORK_TIMEOUT_SECONDS,
                                   'download', '--no-deps',
                                   '--only-binary=:all:', '--index-url', source,
                                   '--dest', recovery_dir, 'qmt-rpyc==' + str(target)]),
                    shell_command([sys.executable, '-m', 'pip', '--timeout', NETWORK_TIMEOUT_SECONDS,
                                   'install', '--index-url', PYPI,
                                   str(recovery_dir / wheel.name) + ('[server]' if server else '')]),
                ]
                artifact = str(wheel) + ('[server]' if server else '')
                dependencies = root / 'dependencies'
                progress(args, 'Downloading dependencies ...')
                _pip(['download', '--only-binary=:all:', '--index-url', PYPI,
                      '--dest', str(dependencies), artifact])
                backup(config)
                phase = 'stopping'
                if running:
                    progress(args, 'Draining the local service ...')
                    processes.stop()
                    stopped = True
                phase = 'installation'
                progress(args, 'Installing {} ...'.format(target))
                _pip(['install', '--no-index', '--find-links', str(dependencies),
                      '--upgrade', '--upgrade-strategy', 'only-if-needed', artifact])
                phase = 'verification'
                _verify(target, server)
        except Exception as exc:
            raise RuntimeError('Update failed during {} (server stopped: {}). {} '
                               'No automatic rollback/start. Repair commands (run only after checking the failure): {}. '
                               'After successful repair: {}'
                               .format(phase, stopped, exc, '; '.join(recovery) or 'retry update', '; '.join(steps))) from exc
        return dict(status='updated', previous_version=str(current), version=str(target),
                    server_stopped=stopped, next_steps=steps,
                    compatibility='Check matching client/server and BigQMT strategy versions before starting.')


def execute(args, server=False, config=None):
    if os.name == 'nt':
        _installed()
        module = 'qmt_rpyc.cli.server' if server else 'qmt_rpyc.cli.client'
        if getattr(getattr(sys.modules['__main__'], '__spec__', None), 'name', '') != module:
            command = [sys.executable, '-m', module, *sys.argv[1:]]
            raise RuntimeError('The Windows console launcher cannot replace itself. '
                               'Run this command in PowerShell: {}'.format(shell_command(command)))
    return perform(args, server, config)
