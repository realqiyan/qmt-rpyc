"""Synchronous side-by-side updates run by the independent managed environment."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

from packaging.version import Version

from qmt_rpyc import processes
from qmt_rpyc.cli import update
from qmt_rpyc.installation import (
    Installation, Release, is_manager, is_release, manifest_path,
    python_path, require_active, server_dir,
)


def _command(argv):
    """Only the manager's own commands are parsed by its version of the CLI."""
    options = iter(argv)
    for value in options:
        if value == '--config':
            next(options, None)
        elif value != '--compact' and not value.startswith('--config='):
            return value
    return None


def route(argv, server):
    """Keep a stable management entry even when the active release is older."""
    manager = is_manager()
    if not manager and not is_release(sys.prefix):
        return None
    command = _command(argv)
    maintenance = command == 'update' or (server and command in ('rollback', 'uninstall'))
    if not manager:
        if command in ('--help', '-h', '--version', '-V'):
            return None  # Check a candidate CLI before it becomes active.
        require_active()
        if not maintenance:
            return None
        prefix = server_dir() / 'manager'
    elif maintenance:
        return None
    else:
        installation = Installation.read()
        prefix = installation.active.prefix
        if (server and installation.config and
                not any(arg == '--config' or arg.startswith('--config=') for arg in argv) and
                not (command == 'restart' and processes.running(prefix))):
            argv = ['--config', installation.config, *argv]
    module = 'qmt_rpyc.cli.server' if server else 'qmt_rpyc.cli.client'
    return subprocess.call([str(python_path(prefix)), '-I', '-m', module, *argv])


def _legacy(source, locks):
    """Inspect the selected Python environment without invoking its updater."""
    python = python_path(server_dir() / 'venv')
    if source:
        path = Path(source).expanduser().absolute()
        if path.name.lower() == 'qmt-rpyc-server.exe' and path.parent.name.lower() == 'scripts':
            if not path.is_file():
                raise FileNotFoundError(path)
            python = python_path(path.parent.parent)
        elif path.name.lower() in ('python.exe', 'python', 'python3'):
            python = path
        else:
            raise ValueError('Pass the original Scripts\\qmt-rpyc-server.exe or python.exe after --migrate')
    expected = python.parent
    if expected.name.lower() in ('scripts', 'bin'):
        expected = expected.parent
    # Do not inspect package metadata while a legacy pip worker is changing it.
    locks.enter_context(processes.command_lock(expected, action='migration'))
    program = '''
import importlib.metadata as metadata, json, sys
dist = metadata.distribution('qmt-rpyc')
if json.loads(dist.read_text('direct_url.json') or '{}').get('dir_info', {}).get('editable'):
    raise RuntimeError('Cannot migrate an editable checkout')
print(json.dumps([sys.prefix, dist.version]))
'''
    result = subprocess.run([str(python), '-I', '-c', program],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError('Failed to inspect {}: {}'.format(python, result.stderr.strip()))
    prefix, version = json.loads(result.stdout)
    if Path(prefix).resolve() != expected.resolve() or not python_path(Path(prefix)).samefile(python):
        raise ValueError('Cannot identify the original interpreter. Pass its python.exe after --migrate.')
    return Release('external', str(Version(version)), prefix)


def _write_launchers():
    directory = server_dir() / 'bin'
    directory.mkdir(exist_ok=True)
    for role in ('server', 'client'):
        path = directory / ('qmt-rpyc-' + role + '.cmd')
        content = ('@echo off\r\n'
                   '"%~dp0..\\manager\\Scripts\\python.exe" -I -m qmt_rpyc.cli.{} %*\r\n'
                   'exit /b %errorlevel%\r\n').format(role)
        path.write_bytes(content.encode('ascii'))


def _prepare(release, wheel):
    import venv

    # Venv entry points contain absolute paths. Build directly in their final directory.
    venv.EnvBuilder(with_pip=True).create(str(release.prefix))
    python = python_path(release.prefix)
    update._pip(['install', '--only-binary=:all:', '--index-url', update.PYPI,
                 str(wheel) + '[server]'], python=python)


def _verify(release):
    python = python_path(release.prefix)
    if release.external_prefix is None:
        update._pip(['check'], python=python)
    update._verify(Version(release.version), True, python=python)


def _discard(release):
    """Delete only disposable, manager-created environments, never the migrated venv."""
    if release is None or release.external_prefix is not None:
        return None
    try:
        if release.prefix.exists():
            if processes.running(release.prefix):
                return 'Skipped removal of running release ' + release.name
            shutil.rmtree(release.prefix)
    except (OSError, ValueError, RuntimeError) as exc:
        return 'Could not remove unused release {}: {}'.format(release.name, exc)
    return None


def _next_steps(config):
    launcher = server_dir() / 'bin' / 'qmt-rpyc-server.cmd'
    command = [launcher, '--config', config]
    return [update.shell_command(command + [action]) for action in ('check', 'start')]


def _candidate(args, directory, current, wheel):
    if wheel is None:
        wheel, target, _ = update.download(args, directory)
        if target == Version(current.version) or (
                args.target_version is None and target < Version(current.version)):
            return None, None
    else:
        target = update._wheel_version(wheel)
        if target != Version(args.target_version):
            raise RuntimeError('The bootstrap wheel does not match the installer version')
        if current and target < Version(current.version):
            raise RuntimeError('Migration needs an installer at least as recent as the existing service')
    return Release(uuid.uuid4().hex, str(target)), wheel


def change(args, *, config=None, rollback=False, bootstrap_wheel=None, migrate=None):
    """Hold the manager lock and each affected service lock through publication."""
    phase = 'preparation'
    stopped = False
    created = None
    bootstrap = bootstrap_wheel is not None
    saved_config = None
    with ExitStack() as locks:
        action = 'rollback' if rollback else 'migration' if migrate is not None else 'update'
        locks.enter_context(processes.command_lock(action=action))
        if bootstrap:
            if manifest_path().exists():
                raise RuntimeError('Already installed. Use qmt-rpyc-server update.')
            if migrate is None and python_path(server_dir() / 'venv').exists():
                raise RuntimeError('Existing venv found. Use install-server.bat --migrate.')
            current = _legacy(migrate, locks) if migrate is not None else None
            previous = None
        else:
            installation = Installation.read()
            current, previous = installation.active, installation.previous
            saved_config = installation.config
        if current and not bootstrap:
            locks.enter_context(processes.command_lock(current.prefix, action=action))
        if previous:
            locks.enter_context(processes.command_lock(previous.prefix, action=action))
            if processes.running(previous.prefix):
                raise RuntimeError('The previous release is still running. Stop it before switching.')
        if rollback and previous is None:
            raise RuntimeError('No previous managed release is available for rollback.')
        running = bool(current and processes.running(current.prefix))
        if not config and running:
            config = processes.read_state(current.prefix).get('config')
        config = str(Path(config or saved_config or server_dir() / 'config.env').resolve())
        try:
            if rollback:
                candidate = previous
            else:
                with tempfile.TemporaryDirectory(prefix='qmt-rpyc-update-') as temp:
                    candidate, wheel = _candidate(args, Path(temp), current, bootstrap_wheel)
                    if candidate is None:
                        return dict(status='unchanged', version=current.version, server_stopped=False)
                    phase = 'installation'
                    update.progress(args, 'Installing {} into a new environment ...'.format(candidate.version))
                    created = candidate
                    _prepare(candidate, wheel)
            phase = 'verification'
            update.progress(args, 'Checking {} and its dependencies ...'.format(candidate.version))
            _verify(candidate)
            if bootstrap:
                _write_launchers()
            if current:
                update.backup(config)
            result = dict(status='rolled_back' if rollback else 'updated' if current else 'installed',
                          previous_version=current.version if current else None,
                          version=candidate.version, server_stopped=running,
                          next_steps=_next_steps(config),
                          compatibility='Check matching client/server and BigQMT strategy versions before starting.')
            if running:
                phase = 'stopping'
                update.progress(args, 'Draining and stopping {} ...'.format(current.version))
                processes.stop(prefix=current.prefix)
                stopped = True
            phase = 'activation'
            if current:
                # A background start can outlive the command that launched it.
                # Exclude a late instance until the new selection is visible.
                locks.enter_context(processes.instance_lock(current.prefix))
            Installation(candidate, current, config).activate()
        except BaseException as exc:
            # A signal can arrive immediately after os.replace. Never remove a published release.
            if created and (not manifest_path().exists() or Installation.read().active != created):
                warning = _discard(created)
                if warning:
                    print(warning, file=sys.stderr)
            if not isinstance(exc, Exception):
                raise
            raise RuntimeError('Managed update failed during {} (server stopped: {}). {}'
                               .format(phase, stopped, exc)) from exc
        if not rollback:
            warning = _discard(previous)
            if warning:
                result['cleanup_warning'] = warning
        return result


def main():
    parser = argparse.ArgumentParser(description='Bootstrap the managed Windows installation.')
    parser.add_argument('--wheel', type=Path)
    parser.add_argument('--version', dest='target_version')
    parser.add_argument('--repair-manager', action='store_true')
    parser.add_argument('--migrate', nargs='?', const='', metavar='OLD_EXECUTABLE')
    args = parser.parse_args()
    try:
        if not is_manager():
            raise RuntimeError('Run install-server.bat to create the independent manager.')
        if args.repair_manager:
            with processes.command_lock(action='repair-manager'):
                installation = Installation.read()
                _write_launchers()
                print(json.dumps(dict(status='manager_repaired', version=installation.active.version)))
            return 0
        if not args.wheel or not args.target_version:
            parser.error('Bootstrap requires --wheel and --version')
        result = change(args, bootstrap_wheel=args.wheel.resolve(), migrate=args.migrate)
        print(json.dumps(result, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps(dict(status='error', error_message=str(exc))), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
