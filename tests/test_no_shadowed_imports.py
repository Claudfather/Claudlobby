"""No function in the `claudlobby` package assigns a name its module imports.

An assignment anywhere in a function makes that name local to the whole
function, so a call to the imported helper earlier in the same function raises
UnboundLocalError. `_validate_bots` did this to `known_values.hint`, and
`config validate` crashed on an unknown credential source (#1817).

Static: the modules are parsed, never imported.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parent.parent / "claudlobby"

#: (module, function, name) sites that predate this test. A ratchet: the list
#: may only shrink, and a fixed site must be removed from it.
KNOWN = {
    ("standalone/installation.py", "_committed_unit", "platform"):
        "under the in-flight runtime port (#3070); left to that work",
    ("standalone/installation.py", "_native_shell", "platform"):
        "under the in-flight runtime port (#3070); left to that work",
    ("commands/host_owner_setup.py", "_computer_ready", "socket"):
        "predates this test; the function makes no call to the socket module",
}


def _top_level_imports(tree: ast.Module) -> set[str]:
    """Names the module binds by an import outside any function or class."""
    names: set[str] = set()
    pending: list[ast.stmt] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Import):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(a.asname or a.name for a in node.names if a.name != "*")
        elif isinstance(node, (ast.If, ast.Try, ast.With)):
            for field in ("body", "orelse", "finalbody", "handlers"):
                for child in getattr(node, field, []) or []:
                    pending.extend(child.body if isinstance(child, ast.ExceptHandler) else [child])
    return names


def _assigned(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Names a function's own body stores to, not counting nested functions,
    classes, comprehensions (their own scope, so a comprehension variable never
    hides the import from the rest of the function), or names it declares
    global."""
    declared_global: set[str] = set()
    stored: set[str] = set()
    pending: list[ast.AST] = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
                             ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            continue
        if isinstance(node, ast.Global):
            declared_global.update(node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            stored.add(node.id)
        pending.extend(ast.iter_child_nodes(node))
    return stored - declared_global


def _shadowing_sites() -> dict[tuple[str, str, str], int]:
    found: dict[tuple[str, str, str], int] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        imported = _top_level_imports(tree)
        module = path.relative_to(PACKAGE).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for name in sorted(_assigned(node) & imported):
                    found[(module, node.name, name)] = node.lineno
    return found


@pytest.mark.every_push(reason="it reads the whole package, so no changed file names it")
def test_no_function_assigns_a_name_its_module_imports():
    found = _shadowing_sites()
    new = {site: line for site, line in found.items() if site not in KNOWN}
    assert not new, (
        "a function assigns a name its module imports, which makes the import "
        f"unusable in that whole function (#1817); rename the local: {new}")


@pytest.mark.every_push(reason="it reads the whole package, so no changed file names it")
def test_the_known_sites_only_shrink():
    gone = set(KNOWN) - set(_shadowing_sites())
    assert not gone, f"these sites are fixed; remove them from KNOWN: {sorted(gone)}"


def test_the_scan_finds_the_shape_of_1817(tmp_path, monkeypatch):
    """The scanner itself, on the defect it exists for."""
    (tmp_path / "m.py").write_text(
        "from .known_values import hint\n\n"
        "def validate(x):\n"
        "    if x:\n"
        "        hint = 'text'\n"
        "    return hint(x, set())\n\n"
        "def fine(x):\n"
        "    global hint\n"
        "    hint = x\n"
        "    return [hint for hint in x]\n")
    import sys

    monkeypatch.setattr(sys.modules[__name__], "PACKAGE", tmp_path)
    assert _shadowing_sites() == {("m.py", "validate", "hint"): 3}
