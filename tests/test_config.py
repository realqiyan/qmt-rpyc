import pytest

from qmt_rpyc import config


def _clear_client_env(monkeypatch):
    for key in (
        "QMT_RPYC_HOST",
        "QMT_RPYC_PORT",
        "QMT_RPYC_AUTH_KEY",
        "QMT_RPYC_TIMEOUT",
        "QMT_RPYC_TLS_CA",
        "QMT_RPYC_TLS_CERT",
        "QMT_RPYC_TLS_KEY",
    ):
        monkeypatch.delenv(key, raising=False)


def test_profile_round_trip_with_plaintext_fallback(tmp_path, monkeypatch):
    path = tmp_path / "client.toml"
    monkeypatch.setenv("QMT_RPYC_CLIENT_CONFIG", str(path))
    _clear_client_env(monkeypatch)

    saved = config.save_profile(
        "office",
        {"host": "192.168.1.20", "port": 18812, "timeout": 10},
        secret="secret-value",
        store_plaintext=True,
    )

    assert saved == path
    profile = config.resolve_profile("office")
    assert profile["host"] == "192.168.1.20"
    assert profile["port"] == 18812
    assert profile["auth_key"] == "secret-value"
    assert profile["secret_store"] == "config"


def test_profile_defaults_to_env_secret_store(tmp_path, monkeypatch):
    path = tmp_path / "client.toml"
    monkeypatch.setenv("QMT_RPYC_CLIENT_CONFIG", str(path))
    _clear_client_env(monkeypatch)

    config.save_profile(
        "office",
        {"host": "192.168.1.20", "port": 18812},
        secret="must-not-be-written",
        store_plaintext=False,
    )

    stored = config.load_profiles()["office"]
    assert "auth_key" not in stored
    assert stored["secret_store"] == "env"
    assert config.resolve_profile("office").get("auth_key") is None

    monkeypatch.setenv("QMT_RPYC_AUTH_KEY", "env-secret")
    assert config.resolve_profile("office")["auth_key"] == "env-secret"


def test_resolve_default_profile_from_env_without_config_file(tmp_path, monkeypatch):
    path = tmp_path / "client.toml"
    monkeypatch.setenv("QMT_RPYC_CLIENT_CONFIG", str(path))
    _clear_client_env(monkeypatch)
    monkeypatch.setenv("QMT_RPYC_HOST", "10.0.0.8")
    monkeypatch.setenv("QMT_RPYC_AUTH_KEY", "env-only-secret")

    profile = config.resolve_profile()

    assert profile["host"] == "10.0.0.8"
    assert profile["port"] == 18812
    assert profile["timeout"] == 30.0
    assert profile["auth_key"] == "env-only-secret"


def test_resolve_missing_profile_rules(tmp_path, monkeypatch):
    path = tmp_path / "client.toml"
    monkeypatch.setenv("QMT_RPYC_CLIENT_CONFIG", str(path))
    _clear_client_env(monkeypatch)

    with pytest.raises(KeyError, match="default"):
        config.resolve_profile()

    monkeypatch.setenv("QMT_RPYC_AUTH_KEY", "env-only-secret")
    with pytest.raises(KeyError, match="missing"):
        config.resolve_profile("missing")


def test_legacy_keyring_profile_reads_env_without_system_store(tmp_path, monkeypatch):
    path = tmp_path / "client.toml"
    monkeypatch.setenv("QMT_RPYC_CLIENT_CONFIG", str(path))
    _clear_client_env(monkeypatch)
    path.write_text(
        '[profiles.office]\nhost = "192.168.1.20"\nport = 18812\nsecret_store = "keyring"\n',
        encoding="utf-8",
    )

    assert config.resolve_profile("office").get("auth_key") is None
    monkeypatch.setenv("QMT_RPYC_AUTH_KEY", "from-env")
    assert config.resolve_profile("office")["auth_key"] == "from-env"


def test_environment_overrides_profile(tmp_path, monkeypatch):
    path = tmp_path / "client.toml"
    monkeypatch.setenv("QMT_RPYC_CLIENT_CONFIG", str(path))
    _clear_client_env(monkeypatch)
    config.save_profile(
        "default",
        {"host": "127.0.0.1", "port": 18812},
        secret="stored",
        store_plaintext=True,
    )
    monkeypatch.setenv("QMT_RPYC_HOST", "10.0.0.8")
    monkeypatch.setenv("QMT_RPYC_PORT", "19999")
    monkeypatch.setenv("QMT_RPYC_AUTH_KEY", "environment")

    profile = config.resolve_profile()

    assert profile["host"] == "10.0.0.8"
    assert profile["port"] == 19999
    assert profile["auth_key"] == "environment"


def test_delete_profile_removes_entry(tmp_path, monkeypatch):
    path = tmp_path / "client.toml"
    monkeypatch.setenv("QMT_RPYC_CLIENT_CONFIG", str(path))
    config.save_profile(
        "test", {"host": "localhost"}, secret="x" * 16,
        store_plaintext=True,
    )

    assert config.delete_profile("test") is True
    assert config.load_profiles() == {}
