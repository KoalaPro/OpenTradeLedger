"""Regression cases for the repository architecture checks."""

import ast

import pytest

from check_architecture import BACKEND, check_growth, check_imports


def violations(source, path="gate/accounting.py"):
    return check_imports(BACKEND / "adapters" / path, ast.parse(source), {"gate", "bitget"})


@pytest.mark.parametrize("source", [
    "from opentradeledger.adapters.bitget import fees",
    "from ..bitget.fees import calculate",
    "import opentradeledger.adapters.bitget.client as client",
    "from . import transport",
    "from .client import fetch",
])
def test_accounting_import_boundaries(source):
    assert violations(source)


def test_local_calculations_and_adapter_wiring_are_allowed():
    assert not violations("from .fees import calculate")
    assert not violations("from .client import fetch", "gate/adapter.py")
    assert not violations("from .gate.adapter import GateAdapter", "registry.py")
    assert violations("class GateAdapter: pass", "registry.py")


@pytest.mark.parametrize("name,limit", [
    ("web/src/App.tsx", 700),
    ("web/src/App.tsx::App", 250),
    ("backend/src/opentradeledger/core/store.py::load", 250),
])
def test_only_existing_large_units_can_exceed_defaults(name, limit):
    assert not check_growth({name: limit}, {})
    assert check_growth({name: limit + 1}, {})
    previous = {name: limit + 10}
    assert not check_growth({name: limit + 5}, previous)
    assert check_growth({name: limit + 11}, previous)
    assert check_growth({name + "_new": limit + 1}, previous)
