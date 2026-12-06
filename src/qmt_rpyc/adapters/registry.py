"""Explicit server-side adapter selection; importing this module needs no SDK."""
from dataclasses import dataclass
from importlib import import_module
from typing import Mapping
from types import MappingProxyType

DEFAULT_ADAPTER = "bigqmt"


@dataclass(frozen=True)
class Adapter:
    name: str
    sdk_version: str
    package: str

    def connection_type(self):
        return import_module(self.package + ".connection").ConnectionManager

    def create_providers(self, connection=None, workers=8, environment=None):
        factory = import_module(self.package + ".factory")
        return factory.create_providers(connection, workers, environment)

    def storage_strategies(self, providers):
        factory = import_module(self.package + ".factory")
        return factory.storage_strategies(providers)

    def create_debug(self, connection):
        return import_module(self.package + ".debug").DebugGateway(connection)


ADAPTERS: Mapping[str, Adapter] = MappingProxyType({
    "bigqmt": Adapter("bigqmt", "strategy-bridge-v10", "qmt_rpyc.adapters.bigqmt"),
})


def select_adapter(name=DEFAULT_ADAPTER):
    if name not in ADAPTERS:
        raise ValueError("Unknown QMT_RPYC_ADAPTER {!r}; available: {}".format(
            name, ", ".join(ADAPTERS)))
    return ADAPTERS[name]
