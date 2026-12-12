"""Dependency boundaries and installed public model isolation."""
import ast
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path
import subprocess
import sys

from tests.fixtures import service

ROOT = Path(__file__).parents[1] / 'src' / 'qmt_rpyc'


MODULES = {
    ".".join(path.relative_to(ROOT.parent).with_suffix("").parts).removesuffix(".__init__"): path
    for path in ROOT.rglob("*.py")
}


def imports(name, path):
    package = name if path.stem == "__init__" else name.rpartition(".")[0]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                child = f"{base}.{alias.name}"
                yield child if child in MODULES else base


def test_dependencies_respect_runtime_boundaries():
    graph = {}
    packages = {}
    contract_stdlib = {
        "dataclasses", "datetime", "typing", "types", "hashlib", "json", "math", "re", "collections",
    }
    for name, path in MODULES.items():
        dependencies = set(imports(name, path))
        graph[name] = dependencies.intersection(MODULES) - {name}
        package = ".".join(name.split(".")[:2])
        targets = {".".join(module.split(".")[:2]) for module in graph[name]}
        packages.setdefault(package, set()).update(targets - {package})
        for target in dependencies:
            edge = (name, target)
            if name.startswith("qmt_rpyc.contracts"):
                assert (target.partition(".")[0] in contract_stdlib
                        or target.startswith("qmt_rpyc.contracts")), edge
            if package == "qmt_rpyc.adapters":
                assert not target.startswith(("qmt_rpyc.storage", "qmt_rpyc.server")), edge
            if name.startswith(("qmt_rpyc.client", "qmt_rpyc.transport")):
                assert not target.startswith(("qmt_rpyc.server", "qmt_rpyc.adapters",
                                              "qmt_rpyc.storage", "xtquant")), edge
            if name != "qmt_rpyc.cli" and not name.startswith("qmt_rpyc.cli."):
                assert target != "qmt_rpyc.cli" and not target.startswith("qmt_rpyc.cli."), edge
            if name.startswith("qmt_rpyc.server.") and name not in {
                "qmt_rpyc.server.main", "qmt_rpyc.server.config",
            }:
                assert not target.startswith(("xtquant", "qmt_rpyc.adapters.bigqmt",
                                              "qmt_rpyc.adapters.xtquant")), edge
    TopologicalSorter(graph).prepare()
    TopologicalSorter(packages).prepare()


def test_model_import_does_not_load_network_or_sdk():
    subprocess.run([sys.executable, '-c', '''
import sys
from qmt_rpyc.contracts.options import OptionContract
assert 'rpyc' not in sys.modules
assert 'qmt_rpyc.client' not in sys.modules
assert 'xtquant' not in sys.modules
'''], check=True)


def test_rpc_exposes_fixed_calls_and_one_isolated_debug_entry(service):
    assert type(service).get_service_name() == "qmt"
    assert {name for name in vars(type(service)) if name.startswith('exposed_')} == {'exposed_negotiate', 'exposed_call', 'exposed_debug'}
