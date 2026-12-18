"""The Studio imports much of ESFEX inside its functions, where no linter
checks the names: every ``from esfex... import name`` there must resolve.

(File → Import PyPSA Network... failed on a name ``esfex.api.importers``
did not export.)
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

STUDIO = Path(__file__).resolve().parents[1] / "src" / "esfex" / "visualization"


def _lazy_imports(path: Path):
    """``(function, module, name)`` of each absolute esfex import made inside
    a function of *path*."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
                    and node.module.startswith("esfex.")):
                for alias in node.names:
                    yield fn.name, node.module, alias.name


def test_every_name_the_studio_imports_inside_a_function_exists():
    missing = []
    for path in sorted(STUDIO.rglob("*.py")):
        for fn, module, name in _lazy_imports(path):
            mod = importlib.import_module(module)
            if name == "*" or hasattr(mod, name):
                continue
            try:                                    # a submodule
                importlib.import_module(f"{module}.{name}")
            except ImportError:
                missing.append(f"{path.relative_to(STUDIO)}:{fn}: {module}.{name}")
    assert not missing, "\n".join(missing)
