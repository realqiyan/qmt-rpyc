"""The managed launcher publishes complete releases and preserves the last working one."""
from argparse import Namespace
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys

from packaging.version import Version
import pytest

from qmt_rpyc import processes
from qmt_rpyc.cli import deployment, update
from qmt_rpyc.installation import (
    Installation, Release, manifest_path, python_path, server_dir,
)


def arguments(version=None):
    return Namespace(pre=False, target_version=version, compact=True)


@pytest.fixture
def root(tmp_path, monkeypatch):
    for name in ('HOME', 'XDG_STATE_HOME', 'LOCALAPPDATA'):
        monkeypatch.setenv(name, str(tmp_path / '用户 test'))
    root = server_dir()
    (root / 'manager').mkdir(parents=True)
    monkeypatch.setattr(sys, 'prefix', str(root / 'manager'))
    assert processes.runtime_dir().resolve().is_relative_to(tmp_path.resolve())
    return root


@pytest.fixture
def installed(root, monkeypatch):
    current = Release('a' * 32, '0.10.3')
    previous = Release('b' * 32, '0.10.2')
    current.prefix.mkdir(parents=True)
    previous.prefix.mkdir()
    Installation(current, previous).activate()
    events = []

    def download(args, directory):
        events.append('download')
        return directory / 'package.whl', Version(args.target_version or '0.10.4'), update.PYPI

    def install(release, wheel):
        events.append('install')
        release.prefix.mkdir(parents=True)

    def stop(*, prefix):
        assert prefix == current.prefix
        assert Installation.read().active == current
        events.append('stop')

    monkeypatch.setattr(update, 'download', download)
    monkeypatch.setattr(deployment, '_prepare', install)
    monkeypatch.setattr(deployment, '_verify', lambda release: events.append('verify'))
    monkeypatch.setattr(processes, 'stop', stop)
    monkeypatch.setattr(processes, 'launch', lambda *a, **k: pytest.fail('must leave the service stopped'))
    return events


def test_validate_before_stopping_and_atomically_keep_only_previous(installed, root, monkeypatch):
    initial = Installation.read()
    config = root / 'requested configuration.env'
    config.write_text('settings')
    stop = processes.stop
    with ExitStack() as instance:
        instance.enter_context(processes.instance_lock(initial.active.prefix))

        def release(*, prefix):
            stop(prefix=prefix)
            instance.close()

        monkeypatch.setattr(processes, 'stop', release)
        result = deployment.change(arguments(), config=str(config))
    assert installed == ['download', 'install', 'verify', 'stop']
    assert result['status'] == 'updated' and result['server_stopped']
    assert all(str(config) in step for step in result['next_steps'])
    assert next(root.glob('*.backup-*')).read_text() == 'settings'
    selected = Installation.read()
    assert selected.previous == initial.active
    assert selected.active.version == '0.10.4'
    assert selected.active.prefix.is_dir() and selected.previous.prefix.is_dir()
    assert not initial.previous.prefix.exists()


def test_unchanged_and_implicit_downgrade_leave_both_slots_untouched(installed, monkeypatch):
    initial = Installation.read()
    with processes.instance_lock(initial.active.prefix):
        result = deployment.change(arguments(initial.active.version))
        assert result['status'] == 'unchanged'
        monkeypatch.setattr(update, 'download', lambda *a: (None, Version('0.8.0'), update.PYPI))
        assert deployment.change(arguments())['status'] == 'unchanged'
    assert installed == ['download']
    assert initial == Installation.read() and initial.previous.prefix.exists()


def test_explicit_downgrade_and_offline_rollback(installed):
    initial = Installation.read()
    result = deployment.change(arguments('0.9.2'))
    assert result['version'] == '0.9.2'
    assert not result['server_stopped']
    installed.clear()
    result = deployment.change(arguments(), rollback=True)
    assert result['status'] == 'rolled_back'
    assert installed == ['verify']
    assert Installation.read().active == initial.active
    assert Installation.read().previous.version == '0.9.2'


@pytest.mark.parametrize('failure', ['installation', 'verification', 'stopping', 'activation'])
def test_managed_failure_preserves_old_selection_and_cleans_candidate(installed, root, monkeypatch, failure):
    initial = Installation.read()
    before = manifest_path().read_bytes()

    def fail(*a, **k):
        raise RuntimeError('synthetic failure')

    if failure == 'installation':
        def broken_install(candidate, wheel):
            candidate.prefix.mkdir()
            fail()
        monkeypatch.setattr(deployment, '_prepare', broken_install)
    elif failure == 'verification':
        monkeypatch.setattr(deployment, '_verify', fail)
    elif failure == 'stopping':
        monkeypatch.setattr(processes, 'stop', fail)
    else:
        monkeypatch.setattr(Installation, 'activate', fail)

    with ExitStack() as instance:
        instance.enter_context(processes.instance_lock(initial.active.prefix))
        if failure == 'activation':
            stop = processes.stop

            def release(*, prefix):
                stop(prefix=prefix)
                instance.close()

            monkeypatch.setattr(processes, 'stop', release)
        with pytest.raises(RuntimeError, match=failure) as exc:
            deployment.change(arguments())
    assert 'server stopped: {}'.format(failure == 'activation') in str(exc.value)
    assert ('stop' in installed) == (failure == 'activation')
    assert manifest_path().read_bytes() == before
    assert set((root / 'releases').iterdir()) == {initial.active.prefix, initial.previous.prefix}


def test_interruption_during_publish_keeps_selected_release(installed, monkeypatch):
    activate = Installation.activate

    def interrupted(self):
        activate(self)
        raise KeyboardInterrupt

    monkeypatch.setattr(Installation, 'activate', interrupted)
    with pytest.raises(KeyboardInterrupt):
        deployment.change(arguments())
    assert Installation.read().active.prefix.is_dir()


def test_corrupt_previous_release_blocks_rollback_before_stop(installed, monkeypatch):
    initial = Installation.read()

    def reject(release):
        assert release == initial.previous
        raise RuntimeError('invalid CLI')

    monkeypatch.setattr(deployment, '_verify', reject)
    with processes.instance_lock(initial.active.prefix):
        with pytest.raises(RuntimeError, match='invalid CLI'):
            deployment.change(arguments(), rollback=True)
    assert installed == []
    assert initial == Installation.read()


def test_both_manager_and_old_environment_are_locked_before_download(installed):
    initial = Installation.read()
    for prefix in (None, initial.active.prefix, initial.previous.prefix):
        with processes.command_lock(prefix):
            with pytest.raises(RuntimeError, match='command.lock'):
                deployment.change(arguments())
    with processes.instance_lock(initial.previous.prefix):
        with pytest.raises(RuntimeError, match='previous release is still running'):
            deployment.change(arguments())
    assert installed == []


def test_migration_can_switch_same_version_and_does_not_delete_original(installed, root, monkeypatch):
    manifest_path().unlink()
    original = root.parent / 'personal environment'
    original.mkdir()
    legacy = Release('external', '0.10.4', str(original))
    monkeypatch.setattr(deployment, '_legacy', lambda source, locks: legacy)
    monkeypatch.setattr(update, '_wheel_version', lambda wheel: Version('0.10.4'))
    config = root / 'config.env'
    config.write_bytes(b'unchanged config')
    result = deployment.change(arguments('0.10.4'), migrate=str(original),
                               bootstrap_wheel=Path('example.whl'))
    assert result['status'] == 'updated'
    assert Installation.read().previous == legacy
    assert installed == ['install', 'verify']
    assert config.read_bytes() == b'unchanged config'
    for role in ('client', 'server'):
        script = (root / 'bin' / ('qmt-rpyc-' + role + '.cmd')).read_bytes()
        assert b'\r\n' in script and b'\n' not in script.replace(b'\r\n', b'')
        assert b'exit /b %errorlevel%' in script
    deployment.change(arguments('0.10.5'))
    assert original.is_dir()


def test_first_install_publishes_without_a_previous_release(installed, root, monkeypatch):
    manifest_path().unlink()
    monkeypatch.setattr(update, '_wheel_version', lambda wheel: Version('0.10.4'))
    result = deployment.change(arguments('0.10.4'), bootstrap_wheel=Path('example.whl'))
    assert result['status'] == 'installed' and Installation.read().previous is None
    with pytest.raises(RuntimeError, match='No previous'):
        deployment.change(arguments(), rollback=True)
    with pytest.raises(RuntimeError, match='Already installed'):
        deployment.change(arguments('0.10.4'), bootstrap_wheel=Path('example.whl'))


@pytest.mark.parametrize('invalid', ['..', 'x' * 32, '/absolute', 'external', 'manager', 'releases/abc'])
def test_manifest_rejects_invalid_release_directories(root, invalid):
    manifest_path().write_text(json.dumps({'active': {'name': invalid, 'version': '0.10.3'}, 'previous': None}))
    with pytest.raises(RuntimeError, match='Cannot read managed installation'):
        Installation.read()


def test_inactive_cli_cannot_start_even_if_command_was_resolved_before_switch(installed, monkeypatch):
    monkeypatch.setattr(sys, 'prefix', str(Installation.read().previous.prefix))
    with pytest.raises(RuntimeError, match='Inactive'):
        with processes.command_lock():
            pytest.fail('must not start an inactive deployment')
    assert deployment.route(['--help'], server=True) is None
    with pytest.raises(RuntimeError, match='Inactive'):
        deployment.route(['start'], server=True)


def test_stable_entry_dispatches_only_non_maintenance_commands(installed, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, 'call', lambda command: calls.append(command) or 17)
    assert deployment.route(['--config', 'a b.env', '--compact', 'update'], server=True) is None
    assert deployment.route(['--config=c.env', 'rollback'], server=True) is None
    assert deployment.route(['update', '--pre'], server=False) is None
    assert deployment.route(['--config', 'update', 'start'], server=True) == 17
    assert deployment.route(['--version'], server=False) == 17
    assert all(command[0] == str(python_path(Installation.read().active.prefix)) for command in calls)
    assert calls[0][-3:] == ['--config', 'update', 'start']
    assert calls[1][-2:] == ['qmt_rpyc.cli.client', '--version']


def test_client_and_server_both_switch_managed_releases(installed, capsys):
    from qmt_rpyc.cli import client, server

    assert client.main(['update']) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'updated'
    assert server.main(['--compact', 'rollback']) == 0
    assert json.loads(capsys.readouterr().out)['version'] == '0.10.3'


def test_busy_command_surfaces_owner_without_scheduling(installed, capsys):
    from qmt_rpyc.cli import server

    prefix = Installation.read().active.prefix
    with processes.command_lock(prefix, action='restart'):
        assert server.main(['update']) == 1
        output = capsys.readouterr()
        assert not output.out
        message = json.loads(output.err)
        assert message['error_type'] == 'LockBusyError'
        assert 'restart (PID ' in message['error_message']
        assert 'command.lock' in message['error_message']
    assert not (processes.runtime_dir(prefix) / 'command.owner').exists()
    assert not list(processes.runtime_dir().glob('update-*'))
    assert not installed


def test_legacy_lock_with_no_owner_record_is_still_reported(installed):
    prefix = Installation.read().active.prefix
    with processes.FileLock(processes.runtime_dir(prefix) / 'command.lock'):
        with pytest.raises(processes.LockBusyError, match='Wait for the active management command'):
            deployment.change(arguments())
    assert not installed


def test_rollback_keeps_selected_config_and_allows_explicit_override(installed, root, monkeypatch):
    requested = str((root / 'tenant.env').resolve())
    deployment.change(arguments(), config=requested)
    deployment.change(arguments(), rollback=True)
    assert Installation.read().config == requested
    calls = []
    monkeypatch.setattr(subprocess, 'call', lambda cmd: calls.append(cmd) or 0)
    deployment.route(['start'], server=True)
    deployment.route(['--config', 'different.env', 'start'], server=True)
    assert calls[0][-3:] == ['--config', requested, 'start']
    assert calls[1][-3:] == ['--config', 'different.env', 'start']
    assert requested not in calls[1]


def test_uninstall_checks_running_release_and_preserves_external_python(installed, root, monkeypatch):
    from qmt_rpyc.cli import server

    original = Release('external', '0.10.1', str(root.parent / 'original'))
    current = Installation.read().active
    Installation(current, original).activate()
    removed = []
    monkeypatch.setattr(server, '_remove_installation',
                        lambda directories, files, purge: removed.extend(directories + files))
    with processes.instance_lock(current.prefix):
        assert server.main(['uninstall', '--yes']) == 1
    assert not removed
    assert server.main(['uninstall', '--yes']) == 0
    assert root / 'manager' in removed
    assert root / 'releases' in removed
    assert original.prefix not in removed


def test_rejected_candidate_activation_cannot_publish_if_service_appears_late(installed, monkeypatch):
    active = Installation.read().active
    with processes.instance_lock(active.prefix):
        # Simulate an instance that took its lock after the initial service lookup.
        monkeypatch.setattr(processes, 'running', lambda prefix: False)
        with pytest.raises(RuntimeError, match='activation'):
            deployment.change(arguments())
    assert Installation.read().active == active


def test_migration_from_base_python_locks_the_actual_interpreter_prefix(root, monkeypatch):
    from types import SimpleNamespace
    from qmt_rpyc import installation

    prefix = root.parent / 'Python311'
    launcher = prefix / 'Scripts' / 'qmt-rpyc-server.exe'
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    python = prefix / 'python.exe'
    python.touch()
    monkeypatch.setattr(installation, 'os', SimpleNamespace(name='nt', environ=installation.os.environ))

    def inspect(command, **kwargs):
        assert command[0] == str(python)
        with pytest.raises(processes.LockBusyError, match='migration'):
            with processes.command_lock(prefix):
                pytest.fail('the legacy environment must already be locked')
        return subprocess.CompletedProcess(command, 0, json.dumps([str(prefix), '0.10.4']), '')

    monkeypatch.setattr(subprocess, 'run', inspect)
    with ExitStack() as locks:
        legacy = deployment._legacy(launcher, locks)
    assert legacy.prefix == prefix
    with processes.FileLock(processes.runtime_dir(prefix) / 'command.lock'):
        with ExitStack() as locks, pytest.raises(processes.LockBusyError):
            deployment._legacy(launcher, locks)


def test_failed_atomic_replace_keeps_both_original_references(installed, monkeypatch):
    from qmt_rpyc import installation

    initial = Installation.read()

    def fail(source, target):
        assert target == manifest_path()
        raise PermissionError('cannot replace')

    monkeypatch.setattr(installation.os, 'replace', fail)
    with pytest.raises(RuntimeError, match='cannot replace'):
        deployment.change(arguments())
    assert not manifest_path().with_suffix('.tmp').exists()
    assert Installation.read() == initial
