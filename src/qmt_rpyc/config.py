"""Client profile storage and credential resolution."""

import os
import stat
from pathlib import Path

from platformdirs import user_config_dir

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.9-3.10
    import tomli as tomllib

import tomli_w

DEFAULT_PROFILE = "default"


def client_config_path():
    override = os.environ.get("QMT_RPYC_CLIENT_CONFIG")
    if override:
        return Path(override).expanduser()
    return Path(user_config_dir("qmt-rpyc")) / "client.toml"


def load_profiles(path=None):
    config_path = Path(path) if path else client_config_path()
    if not config_path.exists():
        return {}
    with config_path.open("rb") as fp:
        data = tomllib.load(fp)
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict):
        raise ValueError("client config [profiles] must be a table")
    return profiles


def save_profiles(profiles, path=None):
    config_path = Path(path) if path else client_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = config_path.with_suffix(config_path.suffix + ".tmp")
    temp_path.write_text(
        tomli_w.dumps({"profiles": profiles}), encoding="utf-8"
    )
    try:
        temp_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    temp_path.replace(config_path)
    return config_path


def save_profile(name, values, secret=None, store_plaintext=False, path=None):
    profiles = load_profiles(path)
    profiles[name] = {
        key: value for key, value in values.items()
        if value is not None and key not in ("auth_key", "secret_store")
    }
    if secret and store_plaintext:
        profiles[name]["auth_key"] = secret
        profiles[name]["secret_store"] = "config"
    else:
        profiles[name]["secret_store"] = "env"
    return save_profiles(profiles, path)


def delete_profile(name, path=None):
    profiles = load_profiles(path)
    existed = profiles.pop(name, None) is not None
    if existed:
        save_profiles(profiles, path)
    return existed


def resolve_profile(name=DEFAULT_PROFILE, overrides=None, path=None):
    overrides = overrides or {}
    profiles = load_profiles(path)

    env_values = {
        "host": os.environ.get("QMT_RPYC_HOST"),
        "port": os.environ.get("QMT_RPYC_PORT"),
        "auth_key": os.environ.get("QMT_RPYC_AUTH_KEY"),
        "timeout": os.environ.get("QMT_RPYC_TIMEOUT"),
        "ca_certs": os.environ.get("QMT_RPYC_TLS_CA"),
        "certfile": os.environ.get("QMT_RPYC_TLS_CERT"),
        "keyfile": os.environ.get("QMT_RPYC_TLS_KEY"),
    }
    has_env_or_override = any(
        value not in (None, "") for value in env_values.values()
    ) or any(
        value is not None for value in overrides.values()
    )

    if name in profiles:
        profile = dict(profiles[name])
    elif name == DEFAULT_PROFILE and has_env_or_override:
        profile = {}
    else:
        raise KeyError("profile {!r} does not exist".format(name))

    for key, value in env_values.items():
        if value not in (None, ""):
            profile[key] = value
    for key, value in overrides.items():
        if value is not None:
            profile[key] = value

    profile["host"] = profile.get("host", "127.0.0.1")
    profile["port"] = int(profile.get("port", 18812))
    profile["timeout"] = float(profile.get("timeout", 30))
    return profile
