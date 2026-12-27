"""Explicit server-side adapter selection; importing this module needs no SDK."""
from dataclasses import dataclass
from importlib import import_module
from types import MappingProxyType
from typing import Mapping, Type

from .storage_evidence import BigQmtCoverage, QmtCoverage

DEFAULT_ADAPTER = "bigqmt"


@dataclass(frozen=True)
class Adapter:
    name: str
    sdk_version: str
    package: str
    coverage: Type[QmtCoverage]

    def connection_type(self):
        return import_module(self.package + ".connection").ConnectionManager

    def create_providers(self, connection=None, workers=8, environment=None):
        factory = import_module(self.package + ".factory")
        return factory.create_providers(connection, workers, environment)

    def create_debug(self, connection, **kwargs):
        return import_module(self.package + ".debug").DebugGateway(connection, **kwargs)


ADAPTERS: Mapping[str, Adapter] = MappingProxyType({
    "bigqmt": Adapter("bigqmt", "strategy-bridge-v10", "qmt_rpyc.adapters.bigqmt", BigQmtCoverage),
})


def select_adapter(name=DEFAULT_ADAPTER):
    if name not in ADAPTERS:
        raise ValueError("Unknown QMT_RPYC_ADAPTER {!r}; available: {}".format(
            name, ", ".join(ADAPTERS)))
    return ADAPTERS[name]
