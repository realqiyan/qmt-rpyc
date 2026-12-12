"""On-disk layout shared by the independent manager and managed CLI commands."""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import sys
from typing import Optional

from packaging.version import Version


def server_dir():
    base = os.environ.get('LOCALAPPDATA')
    return Path(base) / 'qmt-rpyc' if base else Path.home() / '.qmt-rpyc'


def python_path(prefix):
    if os.name == 'nt' and (prefix / 'python.exe').is_file():
        return prefix / 'python.exe'  # Base Python and Conda installs.
    return prefix / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def is_manager():
    return Path(sys.prefix).resolve() == (server_dir() / 'manager').resolve()


def is_release(prefix):
    prefix = Path(prefix).resolve()
    return prefix.parent == (server_dir() / 'releases').resolve() or (
        prefix == (server_dir() / 'venv').resolve() and manifest_path().is_file()
    )


def manifest_path():
    return server_dir() / 'installation.json'


@dataclass(frozen=True)
class Release:
    name: str
    version: str
    external_prefix: Optional[str] = None

    def __post_init__(self):
        if self.name == 'external':
            if not self.external_prefix or not Path(self.external_prefix).is_absolute():
                raise ValueError('Expected an absolute path to the original Python environment')
            if Path(self.external_prefix).resolve() == (server_dir() / 'manager').resolve():
                raise ValueError('The manager cannot be its own service')
        elif self.external_prefix is not None or not re.fullmatch(r'[0-9a-f]{32}', self.name):
            raise ValueError('Invalid managed release directory')
        Version(self.version)

    @property
    def prefix(self):
        if self.external_prefix is not None:
            return Path(self.external_prefix)
        root = server_dir()
        path = root / 'releases' / self.name
        if path.resolve() != root.resolve() / path.relative_to(root):
            raise ValueError('Managed environment must not be redirected')
        return path


@dataclass(frozen=True)
class Installation:
    active: Release
    previous: Optional[Release] = None
    config: Optional[str] = None

    @classmethod
    def read(cls):
        try:
            data = json.loads(manifest_path().read_text(encoding='utf-8'))
            active = Release(**data['active'])
            previous = Release(**data['previous']) if data['previous'] is not None else None
            if previous and previous.name == active.name:
                raise ValueError('Duplicate managed release')
            config = data.get('config')
            if config is not None and not Path(config).is_absolute():
                raise ValueError('Expected an absolute configuration path')
            return cls(active, previous, config)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise RuntimeError('Cannot read managed installation {}: {}'.format(manifest_path(), exc)) from exc

    def activate(self):
        # The environments never move. Publish both references in one replace.
        path = manifest_path()
        temp = path.with_suffix('.tmp')
        try:
            with temp.open('w', encoding='utf-8') as stream:
                json.dump(asdict(self), stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def require_active():
    """Recheck under the environment command lock, including delayed starts."""
    if is_release(sys.prefix) and Installation.read().active.prefix.resolve() != Path(sys.prefix).resolve():
        raise RuntimeError('Inactive managed release. Use the launcher in {}'.format(server_dir() / 'bin'))
