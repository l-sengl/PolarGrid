"""Tests for Phase 25: "Leerzeichen trimmen" (Trim Whitespaces) for CSV Import & Text-to-Columns."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import polars as pl
import pytest

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.importer import import_csv_to_ipc
from csv_editor.engine.recipe import Recipe, RecipeRunner, format_recipe_as_prompt
from csv_editor.engine.sniffer import sniff_csv
from csv_editor.engine.temp_store import TempStore
from csv_editor.engine.types import CsvExportConfig, CsvImportConfig
from csv_editor.ui.dialogs.import_wizard import ImportWizardDialog
from csv_editor.ui.dialogs.text_to_cols import TextToColumnsDialog
from csv_editor.ui.main_window import MainWindow


def _read_all_rows(engine: CsvEngine) -> dict[str, list[Any]]:
    snap = engine.current_snapshot
    page = engine.fetch_page(0, snap.visible_rows)
    return {c.name: page[c.col_id] for c in snap.columns}


# ---------------------------------------------------------------------------
# 1. CSV Import: Default False, Gang 1 & Gang 2 Parity, Sniffer Preview
# ---------------------------------------------------------------------------


def test_import_config_and_sniffer_default_trim_whitespace_is_false(tmp_path: Path) -> None:
    csv_path = tmp_path / "padded.csv"
    csv_path.write_text(
        "  ID  ;  Name  ;  Ort  \n"
        "  00123  ;  Max Mustermann  ;  Berlin  \n"
        "  00456  ;\tAnna\t;  München  \n",
        encoding="utf-8",
        newline="\n",
    )

    assert CsvImportConfig(path=csv_path).trim_whitespace is False

    res_default = sniff_csv(csv_path)
    assert res_default.detected_config.trim_whitespace is False
    assert res_default.preview_headers == ["ID", "Name", "Ort"]
    assert res_default.preview_rows[0] == ["  00123  ", "  Max Mustermann  ", "  Berlin  "]
    assert res_default.preview_rows[1] == ["  00456  ", "\tAnna\t", "  München  "]

    res_trimmed = sniff_csv(
        csv_path,
        override=CsvImportConfig(
            path=csv_path,
            delimiter=";",
            all_as_text=True,
            trim_whitespace=True,
        ),
    )
    assert res_trimmed.detected_config.trim_whitespace is True
    assert res_trimmed.preview_headers == ["ID", "Name", "Ort"]
    assert res_trimmed.preview_rows[0] == ["00123", "Max Mustermann", "Berlin"]
    assert res_trimmed.preview_rows[1] == ["00456", "Anna", "München"]


@pytest.mark.parametrize("memory_mode", ["eco", "turbo"])
def test_import_trim_whitespace_text_and_leading_zeros_parity(
    tmp_path: Path, memory_mode: str
) -> None:
    """Both Gang 2 ('eco') and Gang 1 ('turbo') preserve/trim whitespace identically."""
    csv_path = tmp_path / "erp_export.csv"
    csv_path.write_text(
        "PLZ;Name;Notiz\n"
        "  00123  ;  Max Mustermann  ;   \n"
        "  04109  ;\tLisa Müller\t;  Berlin  \n",
        encoding="utf-8",
        newline="\n",
    )

    # trim_whitespace=False keeps raw whitespace intact
    with CsvEngine(temp_root=tmp_path / f"tmp_keep_{memory_mode}", memory_mode=memory_mode) as eng:
        snap = eng.load_csv(
            CsvImportConfig(
                path=csv_path,
                delimiter=";",
                all_as_text=True,
                trim_whitespace=False,
            )
        )
        if memory_mode == "turbo":
            assert "Turbo" in snap.description
        data = _read_all_rows(eng)
        assert data["PLZ"] == ["  00123  ", "  04109  "]
        assert data["Name"] == ["  Max Mustermann  ", "\tLisa Müller\t"]
        assert data["Notiz"] == ["   ", "  Berlin  "]

    # trim_whitespace=True strips whitespace and preserves leading zeros in Text columns
    with CsvEngine(temp_root=tmp_path / f"tmp_trim_{memory_mode}", memory_mode=memory_mode) as eng:
        snap = eng.load_csv(
            CsvImportConfig(
                path=csv_path,
                delimiter=";",
                all_as_text=True,
                trim_whitespace=True,
            )
        )
        if memory_mode == "turbo":
            assert "Turbo" in snap.description
        assert all(c.dtype == pl.String() for c in snap.columns)
        data = _read_all_rows(eng)
        assert data["PLZ"] == ["00123", "04109"]
        assert data["Name"] == ["Max Mustermann", "Lisa Müller"]
        assert data["Notiz"] == ["", "Berlin"]


@pytest.mark.parametrize("memory_mode", ["eco", "turbo"])
def test_import_trim_whitespace_auto_type_inference_and_overrides(
    tmp_path: Path, memory_mode: str
) -> None:
    """trim_whitespace=True trims BEFORE type inference & per-column overrides in Gang 1 & 2."""
    csv_path = tmp_path / "typed_padded.csv"
    csv_path.write_text(
        "Menge;Preis;PLZ;Datum;Name;Anzahl\n"
        "  42  ;  12.5  ;  00123  ;  05.03.2026  ;  Max  ;  100  \n"
        "  7  ;  3.25  ;  00456  ;  ungültig  ;  Anna  ;  k.A.  \n",
        encoding="utf-8",
        newline="\n",
    )

    with CsvEngine(temp_root=tmp_path / f"tmp_{memory_mode}", memory_mode=memory_mode) as eng:
        snap = eng.load_csv(
            CsvImportConfig(
                path=csv_path,
                delimiter=";",
                all_as_text=False,
                column_types={2: "text", 3: "date_dmy", 5: "integer"},
                import_date_target_format="YYYY-MM-DD",
                trim_whitespace=True,
            )
        )
        if memory_mode == "turbo":
            assert "Turbo" in snap.description

        dtypes = {c.name: c.dtype for c in snap.columns}
        assert dtypes["Menge"] == pl.Int64()
        assert dtypes["Preis"] == pl.Float64()
        assert dtypes["PLZ"] == pl.String()
        assert dtypes["Datum"] == pl.String()
        assert dtypes["Name"] == pl.String()
        assert dtypes["Anzahl"] == pl.Int64()

        data = _read_all_rows(eng)
        assert data["Menge"] == [42, 7]
        assert data["Preis"] == [12.5, 3.25]
        assert data["PLZ"] == ["00123", "00456"]
        assert data["Datum"] == ["2026-03-05", "ungültig"]
        assert data["Name"] == ["Max", "Anna"]
        assert data["Anzahl"] == [100, "k.A."]


@pytest.mark.parametrize("memory_mode", ["eco", "turbo"])
def test_import_trim_whitespace_multibatch_widening_parity(
    tmp_path: Path, memory_mode: str
) -> None:
    """Streaming schema widening across multiple batches works identically in Gang 1 & Gang 2."""
    csv_path = tmp_path / "widen.csv"
    csv_path.write_text(
        "num_to_float;num_to_text\n"
        "  1  ;  10  \n"
        "  2  ;  20  \n"
        "  3.5  ;  30  \n"
        "  4  ;  40  \n"
        "  5  ;  abc  \n"
        "  6  ;  def  \n",
        encoding="utf-8",
        newline="\n",
    )

    store = TempStore(temp_root=tmp_path / f"store_{memory_mode}", memory_mode=memory_mode)
    try:
        snap = import_csv_to_ipc(
            CsvImportConfig(
                path=csv_path,
                delimiter=";",
                all_as_text=False,
                trim_whitespace=True,
            ),
            temp_store=store,
            batch_size=2,
            memory_mode=memory_mode,
        )
        assert snap.columns[0].dtype == pl.Float64()
        assert snap.columns[1].dtype == pl.String()

        reader = store.open_reader(snap.columns[0].ipc_path)
        col0: list[Any] = []
        col1: list[Any] = []
        for b_idx in range(reader.num_record_batches):
            batch = reader.get_batch(b_idx)
            col0.extend(batch.column(0).to_pylist())
            col1.extend(batch.column(1).to_pylist())
        assert col0 == [1.0, 2.0, 3.5, 4.0, 5.0, 6.0]
        assert col1 == ["10", "20", "30", "40", "abc", "def"]
    finally:
        store.close_all()


# ---------------------------------------------------------------------------
# 2. Text-to-Columns: trim_whitespace, Overlay, Inserted Rows, Undo/Redo
# ---------------------------------------------------------------------------


def test_split_text_to_columns_trim_whitespace_overlay_inserted_and_undo(tmp_path: Path) -> None:
    csv_path = tmp_path / "fruits.csv"
    csv_path.write_text(
        "ID;Liste\n"
        "1;Äpfel, Birnen, Kirschen\n"
        "2;  Bananen ,  Trauben  \n"
        "3;  NurEins  \n",
        encoding="utf-8",
        newline="\n",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as eng:
        snap0 = eng.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        c_list = snap0.columns[1].col_id

        # Edit existing row in EditOverlay + insert a synthetic row (INSERTED_ROW_BIT)
        eng.set_cells([(1, c_list, "  Kiwi ,  Mango ,  Feige  ")])
        eng.insert_rows(3, 1)
        eng.set_cells([(3, c_list, "  A ,  B ,  C  ")])

        # Default (trim_whitespace=False) preserves spaces around delimiter
        snap_raw = eng.split_text_to_columns(c_list, delimiter=",", max_splits=0)
        raw_data = _read_all_rows(eng)
        assert [c.name for c in snap_raw.columns] == [
            "ID",
            "Liste",
            "Liste_1",
            "Liste_2",
            "Liste_3",
        ]
        assert raw_data["Liste_1"] == ["Äpfel", "  Kiwi ", "  NurEins  ", "  A "]
        assert raw_data["Liste_2"] == [" Birnen", "  Mango ", None, "  B "]
        assert raw_data["Liste_3"] == [" Kirschen", "  Feige  ", None, "  C  "]

        # Undo restores previous column list in O(1)
        snap_undone = eng.undo()
        assert [c.name for c in snap_undone.columns] == ["ID", "Liste"]

        # trim_whitespace=True trims physical rows, overlay edits, and inserted rows alike
        snap_trimmed = eng.split_text_to_columns(
            c_list,
            delimiter=",",
            max_splits=0,
            trim_whitespace=True,
        )
        assert [c.name for c in snap_trimmed.columns] == [
            "ID",
            "Liste",
            "Liste_1",
            "Liste_2",
            "Liste_3",
        ]
        trimmed_data = _read_all_rows(eng)
        assert trimmed_data["Liste_1"] == ["Äpfel", "Kiwi", "NurEins", "A"]
        assert trimmed_data["Liste_2"] == ["Birnen", "Mango", None, "B"]
        assert trimmed_data["Liste_3"] == ["Kirschen", "Feige", None, "C"]

        # Undo & Redo preserve trimmed sidecar columns
        eng.undo()
        assert len(eng.current_snapshot.columns) == 2
        eng.redo()
        assert _read_all_rows(eng)["Liste_2"] == ["Birnen", "Mango", None, "B"]

        # max_splits=1 with trim_whitespace=True
        eng.undo()
        eng.split_text_to_columns(c_list, delimiter=",", max_splits=1, trim_whitespace=True)
        lim_data = _read_all_rows(eng)
        assert lim_data["Liste_1"] == ["Äpfel", "Kiwi", "NurEins", "A"]
        assert lim_data["Liste_2"] == ["Birnen, Kirschen", "Mango ,  Feige", None, "B ,  C"]


# ---------------------------------------------------------------------------
# 3. Recipe Persistence, Runner & Prompt Export
# ---------------------------------------------------------------------------


def test_recipe_roundtrip_and_runner_with_trim_whitespace(tmp_path: Path) -> None:
    in1 = tmp_path / "in1.csv"
    in1.write_text(
        "PLZ;Tags\n"
        "  00123  ;  alpha , beta , gamma  \n"
        "  00999  ;  eins , zwei  \n",
        encoding="utf-8",
        newline="\n",
    )
    in2 = tmp_path / "in2.csv"
    in2.write_text(
        "PLZ;Tags\n"
        "  00777  ;  rot , grün , blau  \n",
        encoding="utf-8",
        newline="\n",
    )
    recipe_path = tmp_path / "trim_pipeline.csvrecipe.json"
    out_path = tmp_path / "out.csv"

    with CsvEngine(temp_root=tmp_path / "rec_tmp") as eng:
        snap = eng.load_csv(
            CsvImportConfig(
                path=in1,
                delimiter=";",
                all_as_text=True,
                trim_whitespace=True,
            )
        )
        eng.split_text_to_columns(
            snap.columns[1].col_id,
            delimiter=",",
            max_splits=0,
            trim_whitespace=True,
        )
        eng.export_csv(
            CsvExportConfig(
                path=tmp_path / "out1.csv",
                delimiter=";",
                line_terminator="\n",
            )
        )
        recipe = eng.get_active_recipe(name="Trim-Rezept")
        recipe.save(recipe_path)

    reloaded = Recipe.load(recipe_path)
    assert reloaded.import_config["trim_whitespace"] is True
    assert reloaded.steps[0].kind == "split_text_to_columns"
    assert reloaded.steps[0].params["trim_whitespace"] is True

    prompt = format_recipe_as_prompt(reloaded)
    assert "Leerzeichen trimmen: `True`" in prompt
    assert "Leerzeichen trimmen" in reloaded.steps[0].label

    RecipeRunner.run(
        reloaded,
        input_path=in2,
        output_path=out_path,
        temp_root=tmp_path / "run_tmp",
    )
    assert out_path.read_text(encoding="utf-8").splitlines() == [
        "PLZ;Tags;Tags_1;Tags_2;Tags_3",
        "00777;rot , grün , blau;rot;grün;blau",
    ]

    # Legacy recipe JSON without `trim_whitespace` keys defaults cleanly to False
    legacy_dict = reloaded.to_dict()
    legacy_dict["import_config"].pop("trim_whitespace", None)
    legacy_dict["steps"][0]["params"].pop("trim_whitespace", None)
    legacy_recipe = Recipe.from_dict(legacy_dict)
    legacy_out = tmp_path / "legacy_out.csv"
    RecipeRunner.run(
        legacy_recipe,
        input_path=in2,
        output_path=legacy_out,
        temp_root=tmp_path / "legacy_tmp",
    )
    assert legacy_out.read_text(encoding="utf-8").splitlines() == [
        "PLZ;Tags;Tags_1;Tags_2;Tags_3",
        "  00777  ;  rot , grün , blau  ;  rot ; grün ; blau  ",
    ]


# ---------------------------------------------------------------------------
# 4. UI Tests (ImportWizardDialog, TextToColumnsDialog, MainWindow)
# ---------------------------------------------------------------------------


def test_import_wizard_trim_whitespace_checkbox_and_live_preview(qtbot, tmp_path: Path) -> None:
    csv_path = tmp_path / "wizard_trim.csv"
    csv_path.write_text(
        "PLZ;Stadt\n"
        "  00123  ;  Berlin  \n"
        "  04109  ;  Leipzig  \n",
        encoding="utf-8",
        newline="\n",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as eng:
        dlg = ImportWizardDialog(eng, csv_path)
        qtbot.addWidget(dlg)

        assert dlg.trim_whitespace_check.text() == "Leerzeichen trimmen"
        assert dlg.trim_whitespace_check.isChecked() is False
        assert dlg.get_config().trim_whitespace is False
        assert dlg.preview_table.item(0, 0).text() == "  00123  "
        assert dlg.preview_table.item(0, 1).text() == "  Berlin  "

        dlg.trim_whitespace_check.setChecked(True)
        assert dlg.get_config().trim_whitespace is True
        assert dlg.preview_table.item(0, 0).text() == "00123"
        assert dlg.preview_table.item(0, 1).text() == "Berlin"
        assert dlg.preview_table.item(1, 0).text() == "04109"
        assert dlg.preview_table.item(1, 1).text() == "Leipzig"

        dlg.trim_whitespace_check.setChecked(False)
        assert dlg.get_config().trim_whitespace is False
        assert dlg.preview_table.item(0, 0).text() == "  00123  "
        dlg.close()


def test_text_to_columns_dialog_trim_whitespace_live_preview(qtbot, tmp_path: Path) -> None:
    csv_path = tmp_path / "split_ui.csv"
    csv_path.write_text(
        "Obst\n"
        "Äpfel, Birnen, Kirschen\n"
        "  Banane ,  Mango  \n",
        encoding="utf-8",
        newline="\n",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as eng:
        snap = eng.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        dlg = TextToColumnsDialog(eng, snap.columns, initial_col_idx=0)
        qtbot.addWidget(dlg)

        assert dlg.trim_whitespace_check.text() == "Leerzeichen trimmen"
        assert dlg.trim_whitespace_check.isChecked() is False
        assert dlg.trim_whitespace() is False

        # Backwards-compatible 3-tuple return from get_params()
        col_id, delim, max_splits = dlg.get_params()
        assert col_id == snap.columns[0].col_id
        assert delim == ","
        assert max_splits == 0

        # Untrimmed preview
        assert dlg.preview_table.item(0, 0).text() == "Äpfel"
        assert dlg.preview_table.item(0, 1).text() == " Birnen"
        assert dlg.preview_table.item(0, 2).text() == " Kirschen"
        assert dlg.preview_table.item(1, 0).text() == "  Banane "
        assert dlg.preview_table.item(1, 1).text() == "  Mango  "

        # Enable trim -> live preview immediately removes leading/trailing spaces
        dlg.trim_whitespace_check.setChecked(True)
        assert dlg.trim_whitespace() is True
        assert dlg.preview_table.item(0, 0).text() == "Äpfel"
        assert dlg.preview_table.item(0, 1).text() == "Birnen"
        assert dlg.preview_table.item(0, 2).text() == "Kirschen"
        assert dlg.preview_table.item(1, 0).text() == "Banane"
        assert dlg.preview_table.item(1, 1).text() == "Mango"
        dlg.close()


def test_main_window_text_to_columns_forwards_trim_whitespace(
    qtbot, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    csv_path = tmp_path / "mw_split.csv"
    csv_path.write_text(
        "CSV\n"
        "A, B, C\n"
        "  D ,  E ,  F  \n",
        encoding="utf-8",
        newline="\n",
    )

    win = MainWindow()
    qtbot.addWidget(win)
    try:
        snap = win._engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        win._model.apply_snapshot(snap)
        win._update_ui_state()

        def _fake_exec(self_dlg: TextToColumnsDialog) -> int:
            self_dlg.trim_whitespace_check.setChecked(True)
            return int(TextToColumnsDialog.DialogCode.Accepted)

        monkeypatch.setattr(TextToColumnsDialog, "exec", _fake_exec)
        win.open_text_to_columns_dialog()

        qtbot.waitUntil(lambda: len(win._engine.current_snapshot.columns) == 4, timeout=5000)
        data = _read_all_rows(win._engine)
        assert data["CSV_1"] == ["A", "D"]
        assert data["CSV_2"] == ["B", "E"]
        assert data["CSV_3"] == ["C", "F"]
    finally:
        win.close()
