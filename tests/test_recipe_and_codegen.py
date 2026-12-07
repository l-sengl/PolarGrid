"""Phase 9/12 tests: RecipeRecorder, Undo/Redo sync, RecipeRunner, Headless CLI & AI-Prompt."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import Qt

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.recipe import (
    Recipe,
    RecipeRunner,
    format_recipe_as_prompt,
)
from csv_editor.engine.types import (
    CsvExportConfig,
    CsvImportConfig,
    FilterCondition,
)
from csv_editor.main import main as cli_main
from csv_editor.ui.dialogs.recipe_panel import RecipePanelDialog


def test_recipe_recording_and_undo_redo_sync(tmp_csv_dir: Path, tmp_path: Path) -> None:
    """Verify automatic background recording stays strictly synchronized with Undo & Redo."""
    csv_path = tmp_csv_dir / "undo_recipe.csv"
    csv_path.write_text(
        "id;kunde;status\n1;  Anna  ;OK\n2;  Bernd  ;STORNO\n3;  Clara  ;OK\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        assert len(engine.get_active_recipe().steps) == 0

        # Step 1: Filter
        engine.apply_filters_and_sort(
            [FilterCondition(col_id=snap0.columns[2].col_id, op="equals", value="STORNO")],
            [],
        )
        assert [s.kind for s in engine.get_active_recipe().steps] == ["filter"]

        # Step 2: Delete filtered rows
        engine.delete_filtered_rows(keep_instead_of_delete=False)
        assert [s.kind for s in engine.get_active_recipe().steps] == [
            "filter",
            "delete_filtered_rows",
        ]

        # Step 3: Trim
        engine.transform_text([snap0.columns[1].col_id], mode="trim")
        assert [s.kind for s in engine.get_active_recipe().steps] == [
            "filter",
            "delete_filtered_rows",
            "trim",
        ]

        # Undo 2x -> recipe shrinks back to 1 step
        engine.undo()
        assert [s.kind for s in engine.get_active_recipe().steps] == [
            "filter",
            "delete_filtered_rows",
        ]
        engine.undo()
        assert [s.kind for s in engine.get_active_recipe().steps] == ["filter"]

        # Redo 1x -> step restored
        engine.redo()
        assert [s.kind for s in engine.get_active_recipe().steps] == [
            "filter",
            "delete_filtered_rows",
        ]


def test_recipe_runner_headless_cli_and_prompt_export(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Record CP1252 -> Filter -> Delete Filtered -> =WENN(...) -> Trim -> Export,
    replay via RecipeRunner AND headless CLI `csv-editor run` (without PySide6) -> exact output!
    """
    csv_1 = tmp_csv_dir / "week1_cp1252.csv"
    csv_1.write_bytes(
        (
            "Kunde;Netto;Status\n"
            "  Müller GmbH  ;120;OK\n"
            "  Storno AG  ;500;STORNO\n"
            "  Bäcker KG  ;80;OK\n"
        ).encode("cp1252")
    )

    csv_2 = tmp_csv_dir / "week2_cp1252.csv"
    csv_2.write_bytes(
        (
            "Kunde;Netto;Status\n"
            "  Schröder OHG  ;200;OK\n"
            "  Fehler GmbH  ;999;STORNO\n"
            "  Köhler & Co  ;50;OK\n"
            "  Jäger SE  ;150;OK\n"
        ).encode("cp1252")
    )

    # 1. Record full pipeline interactively on week1
    out_week1 = tmp_path / "week1_out.csv"
    recipe_path = tmp_path / "lieferant.csvrecipe.json"

    with CsvEngine(temp_root=tmp_path / "rec_temp") as engine:
        snap = engine.load_csv(
            CsvImportConfig(
                path=csv_1,
                encoding="cp1252",
                delimiter=";",
                all_as_text=False,
            )
        )
        engine.apply_filters_and_sort(
            [FilterCondition(col_id=snap.columns[2].col_id, op="equals", value="STORNO")],
            [],
        )
        engine.delete_filtered_rows(keep_instead_of_delete=False)
        engine.apply_expression_column(
            target_col_name="Brutto",
            overwrite_col_id=None,
            expr_text="=WENN(B2>100; RUNDEN(B2*1.19; 2); 0)",
            mode="calc",
        )
        engine.transform_text([snap.columns[0].col_id], mode="trim")
        engine.export_csv(
            CsvExportConfig(
                path=out_week1,
                encoding="utf-8",
                delimiter=";",
                line_terminator="\n",
            )
        )

        recipe = engine.get_active_recipe(name="Lieferanten-Bereinigung")
        recipe.save(recipe_path)

    # 2. Reload JSON template and verify format_recipe_as_prompt
    reloaded = Recipe.load(recipe_path)
    assert reloaded.version == 1
    assert len(reloaded.steps) == 4

    prompt_text = format_recipe_as_prompt(reloaded)
    assert "Lieferanten-Bereinigung" in prompt_text
    assert "cp1252" in prompt_text
    assert "```json" in prompt_text
    assert "=WENN(B2>100; RUNDEN(B2*1.19; 2); 0)" in prompt_text

    # 3. Run via RecipeRunner directly
    runner_out = tmp_path / "week2_runner.csv"
    progress_marks: list[int] = []
    RecipeRunner.run(
        reloaded,
        input_path=csv_2,
        output_path=runner_out,
        progress_cb=lambda pct, _msg: progress_marks.append(pct),
        temp_root=tmp_path / "runner_temp",
    )
    assert progress_marks[0] == 0
    assert progress_marks[-1] == 100

    # 4. Run via Headless CLI `main(["run", ...])`
    cli_out = tmp_path / "week2_cli.csv"
    exit_code = cli_main(
        ["run", str(recipe_path), "--input", str(csv_2), "--output", str(cli_out)]
    )
    assert exit_code == 0

    expected_lines = [
        "Kunde;Netto;Status;Brutto",
        "Schröder OHG;200;OK;238.0",
        "Köhler & Co;50;OK;0.0",
        "Jäger SE;150;OK;178.5",
    ]
    assert runner_out.read_text(encoding="utf-8").splitlines() == expected_lines
    assert cli_out.read_text(encoding="utf-8").splitlines() == expected_lines

    # 5. Subprocess check: `csv-editor run` NEVER imports PySide6!
    sub_out = tmp_path / "week2_sub.csv"
    code = (
        "import sys; "
        "from csv_editor.main import main; "
        f"rc = main(['run', {str(recipe_path)!r}, '--input', {str(csv_2)!r}, "
        f"'--output', {str(sub_out)!r}]); "
        "assert rc == 0, f'exit code {rc}'; "
        "assert not any(m.startswith('PySide6') for m in sys.modules), 'PySide6 was imported!'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert sub_out.read_text(encoding="utf-8").splitlines() == expected_lines

    # 6. Error case: missing recipe returns non-zero exit code
    assert cli_main(["run", str(tmp_path / "missing.json"), "--input", str(csv_2)]) != 0


def test_recipe_module_has_no_qt_imports() -> None:
    """Verify AGENTS.md rule: engine/recipe.py never imports PySide6."""
    code = (
        "import sys; import csv_editor.engine.recipe; "
        "assert not any(m.startswith('PySide6') for m in sys.modules)"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_recipe_panel_dialog_ui(qtbot, tmp_csv_dir: Path, tmp_path: Path) -> None:
    """Verify RecipePanelDialog displays CLI command, AI-Prompt spec, and toggles steps live."""
    csv_path = tmp_csv_dir / "panel_ui.csv"
    csv_path.write_text("Name;Wert\n  A  ;10\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        engine.transform_text([snap.columns[0].col_id], mode="trim")
        recipe = engine.get_active_recipe()

        dlg = RecipePanelDialog(recipe)
        qtbot.addWidget(dlg)
        dlg.show()

        assert dlg.step_list.count() == 1
        assert "csv-editor run" in dlg.cli_edit.text()
        assert "Trimmen" in dlg.spec_preview.toPlainText()

        # Disable step -> AI-Prompt spec immediately drops active step
        dlg.step_list.item(0).setCheckState(Qt.CheckState.Unchecked)
        assert "(Keine Transformationsschritte aktiv)" in dlg.spec_preview.toPlainText()
        assert dlg.build_recipe().steps[0].enabled is False
        dlg.close()
