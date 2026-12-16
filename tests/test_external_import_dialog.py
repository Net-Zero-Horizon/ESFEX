"""File > Import from Another Tool: one menu line, the tool chosen from a
list, then that tool's import window."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")


def test_the_tool_is_chosen_and_next_needs_an_existing_model(qapp, tmp_path):
    from esfex.visualization.panels.external_import_dialog import ExternalImportDialog

    dlg = ExternalImportDialog()
    tools = [dlg.tool_combo.itemData(i) for i in range(dlg.tool_combo.count())]
    assert tools == ["pypsa", "osemosys"] and dlg.tool() == "pypsa"
    assert not dlg.next_button.isEnabled()
    dlg.path.setText(str(tmp_path / "none.txt"))
    assert not dlg.next_button.isEnabled()
    model = tmp_path / "model.txt"
    model.write_text("")
    dlg.path.setText(f"  {model}  ")
    assert dlg.next_button.isEnabled() and dlg.source() == str(model)
    dlg.deleteLater()

    dlg = ExternalImportDialog(tool="osemosys", source=str(model))
    assert dlg.tool() == "osemosys" and dlg.next_button.isEnabled()
    dlg.deleteLater()


def test_the_main_window_has_one_import_line_for_every_tool():
    """Each tool of the list has its importer in the main window."""
    import ast
    from pathlib import Path

    from esfex.visualization.panels.external_import_dialog import TOOLS

    src = (Path(__file__).resolve().parents[1] / "src" / "esfex" / "visualization"
           / "main_window.py").read_text(encoding="utf-8")
    methods = {n.name for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef)}
    assert {f"_import_{key}" for key, _, _ in TOOLS} <= methods
    assert "_on_import_external" in methods
    assert "menu.import_pypsa" not in src and "menu.import_osemosys" not in src
