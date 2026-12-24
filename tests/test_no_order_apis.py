"""Hard prohibition #1, enforced by the build rather than by good intentions.

The system must be structurally incapable of placing orders. This test walks
every module in the package and fails if one imports an IBKR order-placement
API or references an order-transmitting symbol.

If this test ever fails, the correct response is to delete the offending code,
not to add an exemption here.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parent.parent / "portfolio_monitor"

# Any library that can reach an order endpoint. The Flex Web Service is a
# read-only reporting API and is reached with plain HTTPS; none of these are
# needed to read a statement.
FORBIDDEN_MODULES = frozenset(
    {
        "ibapi",
        "ib_insync",
        "ib_async",
        "ibflex",
        "ib_trade",
        "ibkr",
        "interactivebrokers",
        "tws",
        "tws_api",
        "ibpy",
        "ib",
    }
)

# Order-transmitting symbols across the common IBKR client libraries. Matched
# as exact identifiers, so ordinary words containing "order" do not trip it.
FORBIDDEN_NAMES = frozenset(
    {
        "placeOrder",
        "place_order",
        "placeOrderAsync",
        "cancelOrder",
        "cancel_order",
        "cancelOrderAsync",
        "modifyOrder",
        "modify_order",
        "reqGlobalCancel",
        "openOrder",
        "openOrders",
        "reqOpenOrders",
        "reqAllOpenOrders",
        "orderStatus",
        "MarketOrder",
        "LimitOrder",
        "StopOrder",
        "StopLimitOrder",
        "BracketOrder",
        "bracketOrder",
        "ComboLeg",
        "EClient",
        "EWrapper",
        "qualifyContracts",
        "reqIds",
        "nextValidId",
        "exerciseOptions",
        "transmit",
    }
)


def _package_modules() -> list[Path]:
    modules = sorted(PACKAGE_ROOT.rglob("*.py"))
    assert modules, f"no modules found under {PACKAGE_ROOT}"
    return modules


def _imported_modules(tree: ast.AST) -> set[str]:
    """Every module name reachable by an import in this file, including the
    root package of a dotted path (`ibapi.client` counts as `ibapi`)."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
            found.add(node.module.split(".")[0])
    return found


@pytest.mark.parametrize("module_path", _package_modules(), ids=lambda p: p.name)
def test_module_imports_no_order_placement_api(module_path: Path) -> None:
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    offending = _imported_modules(tree) & FORBIDDEN_MODULES
    assert not offending, (
        f"{module_path.name} imports an IBKR order-placement library: {sorted(offending)}"
    )


def _referenced_order_symbols(tree: ast.AST) -> set[str]:
    """Forbidden symbols reached by any route the module check would miss.

    Covers attribute access (`client.placeOrder(...)`), a bare name, a
    definition, and — the gap that matters — importing the symbol directly
    from a module that is not itself on the denylist
    (`from mybroker.util import placeOrder`).
    """
    offending: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            offending.add(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NAMES:
            offending.add(node.attr)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name in FORBIDDEN_NAMES:
                offending.add(node.name)
        elif isinstance(node, ast.ImportFrom | ast.Import):
            for alias in node.names:
                for candidate in (alias.name, alias.asname):
                    if candidate in FORBIDDEN_NAMES:
                        offending.add(candidate)
    return offending


@pytest.mark.parametrize("module_path", _package_modules(), ids=lambda p: p.name)
def test_module_references_no_order_symbol(module_path: Path) -> None:
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    offending = _referenced_order_symbols(tree)
    assert not offending, (
        f"{module_path.name} references an order-transmitting symbol: {sorted(offending)}"
    )


def test_the_guard_catches_a_direct_ibkr_client(tmp_path: Path) -> None:
    """Guard against the guard silently passing because the AST walk is wrong."""
    offender = tmp_path / "offender.py"
    offender.write_text(
        "from ibapi.client import EClient\n"
        "def send(app, contract, order):\n"
        "    app.placeOrder(1, contract, order)\n",
        encoding="utf-8",
    )
    tree = ast.parse(offender.read_text(encoding="utf-8"))

    assert _imported_modules(tree) & FORBIDDEN_MODULES == {"ibapi"}
    assert _referenced_order_symbols(tree) == {"EClient", "placeOrder"}


def test_the_guard_catches_an_order_symbol_from_an_unlisted_module(
    tmp_path: Path,
) -> None:
    """The route a module denylist cannot see.

    A wrapper library nobody thought to blocklist can still hand you the one
    function that transmits. The symbol check is what closes this.
    """
    offender = tmp_path / "sneaky.py"
    offender.write_text(
        "from mybroker.helpers import place_order\n"
        "def run(ticket):\n"
        "    return place_order(ticket)\n",
        encoding="utf-8",
    )
    tree = ast.parse(offender.read_text(encoding="utf-8"))

    assert not _imported_modules(tree) & FORBIDDEN_MODULES
    assert "place_order" in _referenced_order_symbols(tree)
