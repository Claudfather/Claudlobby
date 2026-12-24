"""The updater retains this package without the checkout or installed dependencies."""

import ast
from pathlib import Path
import sys


def test_retained_modules_import_only_one_another_and_the_standard_library():
    directory = Path(__file__).resolve().parents[1] / "claudlobby/standalone"
    modules = {path.stem for path in directory.glob("*.py")}
    assert "update_job" in modules
    for path in directory.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if isinstance(node, ast.Import):
                allowed = all(alias.name.split(".")[0] in sys.stdlib_module_names for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    allowed = node.level == 1 and (node.module is None or node.module in modules)
                else:
                    allowed = node.module.split(".")[0] in sys.stdlib_module_names
            else:
                continue
            assert allowed, f"{path.name}:{node.lineno}: {ast.unparse(node)}"
