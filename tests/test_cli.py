"""CLI exercises the same typed contract as the Python client."""
import argparse
import json
from contextlib import contextmanager
from types import SimpleNamespace
import pytest
from qmt_rpyc.cli import client as cli
from qmt_rpyc.contracts.common import BatchResult
from qmt_rpyc.contracts.downloads import TaskRef


def test_api_inspection_does_not_connect(monkeypatch, capsys):
    monkeypatch.setattr(cli, '_connect', lambda args: pytest.fail('network call'))
    assert cli.main(['api', 'list', 'options', '--json']) == 0
    operations = json.loads(capsys.readouterr().out)
    assert set(operations) == {'options.get_expiry_dates', 'options.get_option_chain', 'options.get_contract_details'}
    assert cli.main(['api', 'describe', 'market.get_ticks', '--json']) == 0
    assert json.loads(capsys.readouterr().out)['request']['model'] == 'CodesRequest'


def test_call_validates_request_and_encodes_model(monkeypatch, capsys):
    calls = []
    @contextmanager
    def connect(args):
        def invoke(operation, request):
            calls.append((operation, request))
            return BatchResult(())
        yield SimpleNamespace(_invoke=invoke)
    monkeypatch.setattr(cli, '_connect', connect)
    assert cli.main(['call', 'market.get_ticks', '--payload', '{"codes":[]}']) == 0
    assert json.loads(capsys.readouterr().out) == {'items': []}
    assert calls[0][1].codes == ()
    assert cli.main(['call', 'market.get_ticks', '--payload', '{"codes":["A","A"]}']) != 0
    assert len(calls) == 1


def test_trading_requires_confirmation_before_connecting(monkeypatch, capsys):
    monkeypatch.setattr(cli, '_connect', lambda args: pytest.fail('must not connect'))
    payload = json.dumps(dict(account='test', instrument='600000.SH', side='BUY', quantity=100, pricing='LIMIT', price=1))
    assert cli.main(['call', 'trading.submit_order', '--payload', payload]) == cli.EXIT_CONFIRMATION
    assert json.loads(capsys.readouterr().err)['status'] == 'confirmation_required'


def test_request_file_and_download_creation(monkeypatch, tmp_path, capsys):
    seen = []
    @contextmanager
    def connect(args):
        def invoke(operation, request):
            seen.append(operation)
            return TaskRef('task', 'INDEX_WEIGHTS')
        yield SimpleNamespace(_invoke=invoke)
    monkeypatch.setattr(cli, '_connect', connect)
    request = tmp_path / 'request.json'
    request.write_text('{"operation":"downloads.start_index_weights","payload":{}}')
    assert cli.main(['call', '--request', str(request)]) == 0
    assert json.loads(capsys.readouterr().out) == {'task_id': 'task', 'kind': 'INDEX_WEIGHTS'}
    assert seen == ['downloads.start_index_weights']


def test_profile_initialization_defaults_to_env_secret_store(monkeypatch, capsys):
    saved = []
    monkeypatch.delenv('QMT_RPYC_AUTH_KEY', raising=False)
    monkeypatch.setattr(cli, 'load_profiles', lambda: {})
    monkeypatch.setattr(cli, 'save_profile', lambda *a, **kw: saved.append((a, kw)) or '/tmp/profile')
    assert cli.main(['init', '--non-interactive', '--host', '10.0.0.8']) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['secret_store'] == 'env'
    assert saved[0][1]['secret'] is None
    assert saved[0][1]['store_plaintext'] is False


def test_profile_initialization_retains_secret_storage_controls(monkeypatch, capsys):
    saved = []
    monkeypatch.setenv('QMT_RPYC_AUTH_KEY', 'synthetic-secret')
    monkeypatch.setattr(cli, 'load_profiles', lambda: {})
    monkeypatch.setattr(cli, 'save_profile', lambda *a, **kw: saved.append((a, kw)) or '/tmp/profile')
    assert cli.main(['init', '--non-interactive', '--store-plaintext']) == 0
    output = capsys.readouterr().out
    assert 'synthetic-secret' not in output
    assert json.loads(output)['secret_store'] == 'config'
    assert saved[0][1]['secret'] == 'synthetic-secret'
    assert saved[0][1]['store_plaintext'] is True


def test_profile_initialization_store_plaintext_requires_key(monkeypatch, capsys):
    monkeypatch.delenv('QMT_RPYC_AUTH_KEY', raising=False)
    monkeypatch.setattr(cli, 'load_profiles', lambda: {})
    assert cli.main(['init', '--non-interactive', '--store-plaintext']) == cli.EXIT_USAGE
    assert 'QMT_RPYC_AUTH_KEY' in capsys.readouterr().err


def _assert_all_commands_and_arguments_described(parser):
    assert parser.description
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            visible_help = {
                choice.dest: choice.help for choice in action._choices_actions
            }
            for name, child in action.choices.items():
                assert visible_help.get(name), f'missing help for subcommand {name}'
                _assert_all_commands_and_arguments_described(child)
        elif action.help is not argparse.SUPPRESS:
            assert action.help, f'missing help for argument {action.dest} in {parser.prog}'


def test_all_client_command_levels_and_arguments_have_help():
    _assert_all_commands_and_arguments_described(cli.build_parser())


def test_all_server_command_levels_and_arguments_have_help():
    from qmt_rpyc.cli import server as server_cli

    _assert_all_commands_and_arguments_described(server_cli.build_parser())


def test_api_help_hides_unused_connection_flags_but_accepts_profile(monkeypatch, capsys):
    parser = cli.build_parser()
    api_parser = next(
        a.choices['api'] for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    help_text = api_parser.format_help()
    for hidden_flag in ('--profile', '--host', '--port', '--timeout'):
        assert hidden_flag not in help_text
    monkeypatch.setattr(cli, '_connect', lambda args: pytest.fail('network call'))
    assert cli.main(['api', '--profile', 'default', 'list', 'options', '--json']) == 0
    assert 'options.get_option_chain' in json.loads(capsys.readouterr().out)


def test_debug_call_help_hides_legacy_trader_confirmation_flag():
    parser = cli.build_parser()
    debug_parser = next(
        a.choices['debug'] for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    debug_call_parser = next(
        a.choices['call'] for a in debug_parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    help_text = debug_call_parser.format_help()
    assert '--confirm-trading' not in help_text
    assert 'trader.*' not in help_text
