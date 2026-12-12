"""Shared server configuration preserves init and runtime behavior."""
import os

import pytest

from qmt_rpyc.server import config


@pytest.fixture
def clean_env(monkeypatch):
    names = config.env_defaults()
    monkeypatch.setattr(os, 'environ', {key: value for key, value in os.environ.items() if key not in names})


def test_init_host_default_and_runtime_fallback_remain_distinct(clean_env, tmp_path):
    path = tmp_path / 'config.env'
    assert config.load_config(path)['host'] == '0.0.0.0'
    config.write_env(path, {})
    loaded = config.load_config(path)
    assert loaded['host'] == '127.0.0.1'
    assert loaded['port'] == 18812
    assert loaded['heartbeat_interval'] == 30
    assert loaded['bigqmt_timeout'] == 30


def test_environment_overrides_file_without_rewriting_it(clean_env, tmp_path, monkeypatch):
    path = tmp_path / 'config.env'
    config.write_env(path, {'QMT_RPYC_PORT': '12345', 'QMT_RPYC_ADAPTER': 'bigqmt'})
    before = path.read_bytes()
    monkeypatch.setenv('QMT_RPYC_PORT', '23456')
    monkeypatch.setenv('QMT_RPYC_DEBUG', 'true')
    loaded = config.load_config(path)
    assert loaded['port'] == 23456 and loaded['debug']
    assert loaded['adapter'] == 'bigqmt'
    assert path.read_bytes() == before


@pytest.mark.parametrize('name,value', [
    ('QMT_RPYC_PORT', '0'),
    ('QMT_BATCH_MAX_WORKERS', '0'),
    ('QMT_RPYC_BIGQMT_TIMEOUT', '121'),
    ('QMT_HEARTBEAT_INTERVAL', '0'),
    ('QMT_RPYC_DEBUG', 'maybe'),
])
def test_invalid_environment_still_rejected(clean_env, tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        config.load_config(tmp_path / 'absent.env')


def test_legacy_xtquant_keys_in_config_are_ignored(clean_env, tmp_path):
    path = tmp_path / 'legacy.env'
    path.write_text(
        'QMT_PATH=C:/old/userdata_mini\n'
        'QMT_XTQUANT_PATH=C:/old/xtquant\n'
        'QMT_SESSION_ID=not-even-an-int\n'
        'QMT_RPYC_AUTH_KEY=valid-key\n',
        encoding='utf-8',
    )
    loaded = config.load_config(path)
    assert loaded['adapter'] == 'bigqmt'
    assert loaded['auth_key'] == 'valid-key'


def test_missing_optional_credentials_remain_none(clean_env, tmp_path):
    loaded = config.load_config(tmp_path / 'absent.env')
    assert loaded['auth_key'] is None
    assert loaded['tls_keyfile'] is None and loaded['tls_certfile'] is None


def test_server_config_is_local_to_one_launch(clean_env, tmp_path, monkeypatch):
    first, second = tmp_path / 'a.env', tmp_path / 'b.env'
    first.write_text(
        'QMT_RPYC_HOST=from-file\nQMT_RPYC_CACHE_SOURCE=${QMT_RPYC_HOST}\n'
        'QMT_RPYC_PORT=22110\nQMT_RPYC_DEBUG=yes\nQMT_RPYC_AUTH_KEY=synthetic\n'
        'QMT_BATCH_MAX_WORKERS=3\nUNRELATED=ignored\n', encoding='utf-8',
    )
    second.write_text('QMT_RPYC_PORT=22111\n', encoding='utf-8')
    monkeypatch.setenv('QMT_RPYC_HOST', 'from-env')
    original = dict(os.environ)
    a = config.load_config(first)
    b = config.load_config(second)
    assert dict(os.environ) == original
    assert a['cache_source'] == 'from-env'
    assert (a['port'], a['debug'], a['batch_workers']) == (22110, True, 3)
    assert (b['port'], b['debug'], b['batch_workers']) == (22111, False, 8)
    assert a['auth_key'] == 'synthetic' and b['auth_key'] is None


def test_failed_load_does_not_change_the_next_launch(clean_env, tmp_path):
    path = tmp_path / 'config.env'
    path.write_text('QMT_RPYC_PORT=0\n', encoding='utf-8')
    with pytest.raises(ValueError, match='QMT_RPYC_PORT'):
        config.load_config(path)
    path.write_text('QMT_RPYC_PORT=12345\n', encoding='utf-8')
    assert config.load_config(path)['port'] == 12345


def test_effective_values_snapshot_explicit_overrides_without_mutating_files(clean_env, tmp_path, monkeypatch):
    path = tmp_path / 'config.env'
    path.write_text('QMT_BATCH_MAX_WORKERS=3\nQMT_RPYC_PORT=20101\n', encoding='utf-8')
    saved = {'QMT_RPYC_PORT': '20102'}
    assert config.effective_values(path, saved)['QMT_RPYC_PORT'] == '20102'
    cfg = config.load_config(path)
    monkeypatch.setenv('QMT_RPYC_PORT', '20103')
    monkeypatch.setenv('QMT_BATCH_MAX_WORKERS', '6')
    assert config.effective_values(path, saved)['QMT_RPYC_PORT'] == '20103'
    assert config.batch_workers(cfg) == 3
    assert config.batch_workers({}) == 6
    assert config.load_config(path)['batch_workers'] == 6
    assert saved == {'QMT_RPYC_PORT': '20102'}


def test_disabled_dotenv_skips_file_but_keeps_environment(clean_env, tmp_path, monkeypatch):
    path = tmp_path / 'config.env'
    path.write_text('QMT_RPYC_PORT=10101\nQMT_RPYC_DEBUG=1\n', encoding='utf-8')
    monkeypatch.setenv('PYTHON_DOTENV_DISABLED', 'true')
    monkeypatch.setenv('QMT_RPYC_PORT', '10102')
    cfg = config.load_config(path)
    assert cfg['port'] == 10102
    assert not cfg['debug']


@pytest.mark.parametrize('default_encoding', ['gbk', 'cp1252'])
def test_config_keeps_utf8_values_under_windows_code_pages(clean_env, tmp_path, monkeypatch, default_encoding):
    from dotenv import main as dotenv_main

    def local_open(path, *args, **kwargs):
        kwargs['encoding'] = kwargs.get('encoding') or default_encoding
        return open(path, *args, **kwargs)

    monkeypatch.setattr(dotenv_main, 'open', local_open, raising=False)
    path = tmp_path / 'config.env'
    log_dir = r'D:\用户\行情记录'
    config.write_env(path, {'QMT_RPYC_LOG_DIR': log_dir})
    assert config.read_env(path)['QMT_RPYC_LOG_DIR'] == log_dir
    assert config.load_config(path)['log_dir'] == log_dir
    path.write_text('QMT_RPYC_HOST=first-value\n', encoding='utf-8-sig')
    assert config.load_config(path)['host'] == 'first-value'


def test_windows_preserves_mixed_case_listener_and_tls_settings(clean_env, monkeypatch, tmp_path):
    monkeypatch.setattr(config, '_WINDOWS', True, raising=False)
    path = tmp_path / "config.env"
    path.write_text("qmt_rpyc_host=127.0.0.1\nQmt_Rpyc_Tls_Cert=server.pem\n"
                    "qmt_rpyc_tls_KEY=server.key\n", encoding="utf-8")
    monkeypatch.setenv("QMT_RPYC_AUTH_KEY", "synthetic")
    cfg = config.load_config(path)
    config.validate_config(cfg)
    assert (cfg["host"], cfg["tls_certfile"], cfg["tls_keyfile"]) == ("127.0.0.1", "server.pem", "server.key")
    monkeypatch.setenv("QMT_RPYC_HOST", "localhost")
    assert config.load_config(path)["host"] == "localhost"
    path.write_text("qmt_rpyc_host=127.0.0.1\nQMT_RPYC_HOST=0.0.0.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="QMT_RPYC_HOST"):
        config.load_config(path)


def test_runtime_expands_saved_overrides_with_environment_precedence(clean_env, tmp_path, monkeypatch):
    path = tmp_path / "config.env"
    path.write_text('QMT_SAVED_PORT=21000\nQMT_RPYC_PORT=${QMT_SAVED_PORT}\n', encoding='utf-8')
    monkeypatch.delenv("QMT_SAVED_PORT", raising=False)
    saved = {"QMT_SAVED_PORT": "21001"}
    assert config.effective_values(path, saved)["QMT_RPYC_PORT"] == "21001"
    monkeypatch.setenv("QMT_SAVED_PORT", "21002")
    assert config.effective_values(path, saved)["QMT_RPYC_PORT"] == "21002"
    assert config.read_env(path)["QMT_RPYC_PORT"] == "21000"


def test_server_does_not_use_unexpanded_secrets_without_dotenv(clean_env, tmp_path, monkeypatch):
    import sys
    path = tmp_path / "config.env"
    path.write_text('QMT_RPYC_AUTH_KEY=${SECRET_FOR_TEST}\n', encoding="utf-8")
    monkeypatch.setitem(sys.modules, "dotenv", None)
    monkeypatch.setitem(sys.modules, "dotenv.main", None)
    with pytest.raises(ModuleNotFoundError):
        config.load_config(path)
