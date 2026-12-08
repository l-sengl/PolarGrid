"""Phase 18 tests: LibreOffice-style per-column dropdowns in ImportWizardDialog & import parity."""

from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest
from PySide6.QtWidgets import QApplication

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.dates import IMPORT_COLUMN_TYPE_OPTIONS
from csv_editor.engine.importer import import_csv_to_ipc
from csv_editor.engine.temp_store import TempStore
from csv_editor.engine.types import (
    CsvExportConfig,
    CsvImportConfig,
    FilterCondition,
    MemoryMode,
    SortSpec,
)
from csv_editor.ui.dialogs.import_wizard import ImportWizardDialog


def _select_combo_data(combo, data_value: str) -> None:
    idx = combo.findData(data_value)
    assert idx >= 0, f"Option {data_value!r} not found in QComboBox"
    combo.setCurrentIndex(idx)


def test_per_column_dropdowns_initial_state_and_options(qtbot, tmp_path: Path) -> None:
    """Every preview column has its own dropdown starting on 'text' when all_as_text is active."""
    csv_file = tmp_path / "sample.csv"
    csv_file.write_text(
        "plz;datum;betrag;anzahl\n"
        "01067;04.05.2026;12,50;0042\n"
        "00123;31.12.2025;1.234,56;0007\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        wiz = ImportWizardDialog(engine, csv_file)
        qtbot.addWidget(wiz)

        assert wiz.all_as_text_check.isChecked() is True
        assert len(wiz.column_type_combos) == 4
        assert wiz.preview_table.columnCount() == 4
        assert wiz.preview_table.rowCount() == 2

        expected_option_values = [val for _label, val in IMPORT_COLUMN_TYPE_OPTIONS]
        for col_idx in range(4):
            combo = wiz.column_type_combo_for(col_idx)
            actual_values = [combo.itemData(i) for i in range(combo.count())]
            assert actual_values == expected_option_values
            assert combo.currentData() == "text"
            header = wiz.preview_table.horizontalHeaderItem(col_idx)
            assert header is not None
            assert "[Text]" in header.text()

        cfg = wiz.get_config()
        assert cfg.all_as_text is True
        assert cfg.column_types == {}
        wiz.close()


def test_single_column_change_unchecks_all_as_text_and_preserves_other_text_columns(
    qtbot, tmp_path: Path
) -> None:
    """Changing one column from Text to Date/Number/Standard unchecks all_as_text & keeps others."""
    csv_file = tmp_path / "mixed.csv"
    csv_file.write_text(
        "plz;datum;betrag;anzahl\n"
        "01067;04.05.2026;12,50;0042\n"
        "00123;31.12.2025;1.234,56;0007\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        wiz = ImportWizardDialog(engine, csv_file)
        qtbot.addWidget(wiz)

        # 1. Switch column 1 ('datum') to Datum (TMJ) directly via its own dropdown
        _select_combo_data(wiz.column_type_combo_for(1), "date_dmy")

        assert wiz.all_as_text_check.isChecked() is False
        assert [c.currentData() for c in wiz.column_type_combos] == [
            "text",
            "date_dmy",
            "text",
            "text",
        ]
        cfg1 = wiz.get_config()
        assert cfg1.all_as_text is False
        assert cfg1.column_types == {0: "text", 1: "date_dmy", 2: "text", 3: "text"}
        assert wiz.preview_table.item(0, 1).text() == "2026-05-04"
        assert "[TMJ]" in wiz.preview_table.horizontalHeaderItem(1).text()
        assert "[Text]" in wiz.preview_table.horizontalHeaderItem(0).text()

        # 2. Switch column 3 ('anzahl') to Standard ("auto")
        _select_combo_data(wiz.column_type_combo_for(3), "auto")
        assert wiz.all_as_text_check.isChecked() is False
        assert [c.currentData() for c in wiz.column_type_combos] == [
            "text",
            "date_dmy",
            "text",
            "auto",
        ]
        cfg2 = wiz.get_config()
        assert cfg2.all_as_text is False
        assert cfg2.column_types == {0: "text", 1: "date_dmy", 2: "text"}

        # 3. Switch column 2 ('betrag') to Zahl ("number")
        _select_combo_data(wiz.column_type_combo_for(2), "number")
        assert [c.currentData() for c in wiz.column_type_combos] == [
            "text",
            "date_dmy",
            "number",
            "auto",
        ]
        assert wiz.preview_table.item(0, 2).text() == "12.5"
        assert "[Zahl]" in wiz.preview_table.horizontalHeaderItem(2).text()

        # 4. Re-checking 'all_as_text' resets every column dropdown back to Text
        wiz.all_as_text_check.setChecked(True)
        assert [c.currentData() for c in wiz.column_type_combos] == [
            "text",
            "text",
            "text",
            "text",
        ]
        cfg3 = wiz.get_config()
        assert cfg3.all_as_text is True
        assert cfg3.column_types == {}
        assert wiz.preview_table.item(0, 1).text() == "04.05.2026"
        assert wiz.preview_table.item(0, 2).text() == "12,50"

        # 5. Manually unchecking 'all_as_text' switches all columns to Standard ("auto")
        wiz.all_as_text_check.setChecked(False)
        assert [c.currentData() for c in wiz.column_type_combos] == [
            "auto",
            "auto",
            "auto",
            "auto",
        ]
        cfg4 = wiz.get_config()
        assert cfg4.all_as_text is False
        assert cfg4.column_types == {}

        # 6. Reverse feedback: manually setting every column back to Text re-checks all_as_text
        for col_idx in range(3):
            _select_combo_data(wiz.column_type_combo_for(col_idx), "text")
            assert wiz.all_as_text_check.isChecked() is False

        _select_combo_data(wiz.column_type_combo_for(3), "text")
        assert wiz.all_as_text_check.isChecked() is True
        assert [c.currentData() for c in wiz.column_type_combos] == [
            "text",
            "text",
            "text",
            "text",
        ]
        cfg5 = wiz.get_config()
        assert cfg5.all_as_text is True
        assert cfg5.column_types == {}

        # 7. Switching a single column from Text directly to Standard ("auto")
        _select_combo_data(wiz.column_type_combo_for(0), "auto")
        assert wiz.all_as_text_check.isChecked() is False
        assert [c.currentData() for c in wiz.column_type_combos] == [
            "auto",
            "text",
            "text",
            "text",
        ]
        cfg6 = wiz.get_config()
        assert cfg6.all_as_text is False
        assert cfg6.column_types == {1: "text", 2: "text", 3: "text"}
        wiz.close()


def test_dropdown_alignment_during_horizontal_scroll_resize_and_delimiter_change(
    qtbot, tmp_path: Path
) -> None:
    """Per-column dropdowns stay aligned when scrolling, resizing columns, or changing delimiter."""
    headers = [f"col_{i}" for i in range(12)]
    row1 = [f"val_{i}" for i in range(12)]
    csv_file = tmp_path / "wide.csv"
    csv_file.write_text(";".join(headers) + "\n" + ";".join(row1) + "\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        wiz = ImportWizardDialog(engine, csv_file)
        qtbot.addWidget(wiz)
        wiz.resize(700, 500)
        wiz.show()
        QApplication.processEvents()

        assert len(wiz.column_type_combos) == 12
        hheader = wiz.preview_table.horizontalHeader()

        # Check alignment before scrolling
        for i in range(3):
            combo = wiz.column_type_combo_for(i)
            assert abs(combo.x() - (hheader.sectionViewportPosition(i) + 1)) <= 1
            assert abs(combo.width() - (hheader.sectionSize(i) - 2)) <= 1

        # Resize column 0 and verify dropdown width + column 1 position follow immediately
        hheader.resizeSection(0, 210)
        QApplication.processEvents()
        assert abs(wiz.column_type_combo_for(0).width() - 208) <= 1
        assert abs(wiz.column_type_combo_for(1).x() - (hheader.sectionViewportPosition(1) + 1)) <= 1

        # Scroll horizontally and verify alignment tracks viewport position
        hbar = wiz.preview_table.horizontalScrollBar()
        assert hbar.maximum() > 0
        hbar.setValue(hbar.maximum() // 2)
        QApplication.processEvents()
        for i in range(12):
            combo = wiz.column_type_combo_for(i)
            assert abs(combo.x() - (hheader.sectionViewportPosition(i) + 1)) <= 1

        # Change delimiter to ',' -> 1 column, then back to ';' -> 12 columns
        _select_combo_data(wiz.delimiter_combo, ",")
        QApplication.processEvents()
        assert wiz.preview_table.columnCount() == 1
        assert len(wiz.column_type_combos) == 1
        assert wiz.column_type_combo_for(0).currentData() == "text"

        _select_combo_data(wiz.delimiter_combo, ";")
        QApplication.processEvents()
        assert wiz.preview_table.columnCount() == 12
        assert len(wiz.column_type_combos) == 12
        assert all(c.currentData() == "text" for c in wiz.column_type_combos)
        wiz.close()


@pytest.mark.parametrize("mem_mode", ["eco", "turbo"])
def test_end_to_end_mixed_column_types_from_wizard_both_gears(
    qtbot, tmp_path: Path, mem_mode: MemoryMode
) -> None:
    """Import config produced by per-column dropdowns behaves identically in Gang 1 & Gang 2."""
    csv_file = tmp_path / "e2e_mixed.csv"
    csv_file.write_text(
        "plz;datum;betrag;anzahl;notiz\n"
        "01067;04.05.2026;12,50;0042;Hallo\n"
        "00099;31.12.2025;1.234,56;0007;Welt\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / f"temp_{mem_mode}", memory_mode=mem_mode) as engine:
        wiz = ImportWizardDialog(engine, csv_file)
        qtbot.addWidget(wiz)

        # Starts on all_as_text=True -> modify cols 1, 2, 3 while cols 0 & 4 stay Text
        _select_combo_data(wiz.column_type_combo_for(1), "date_dmy")
        _select_combo_data(wiz.column_type_combo_for(2), "number")
        _select_combo_data(wiz.column_type_combo_for(3), "auto")

        cfg = wiz.get_config()
        assert cfg.all_as_text is False
        assert cfg.column_types == {0: "text", 1: "date_dmy", 2: "number", 4: "text"}
        wiz.close()

        snap = engine.load_csv(cfg)
        assert [c.dtype for c in snap.columns] == [
            pl.String,
            pl.String,
            pl.Float64,
            pl.Int64,
            pl.String,
        ]
        page = engine.fetch_page(0, 2)
        c0, c1, c2, c3, c4 = [c.col_id for c in snap.columns]
        # Leading zeros strictly preserved in forced-"text" column 0
        assert page[c0] == ["01067", "00099"]
        # Date column normalized to ISO YYYY-MM-DD
        assert page[c1] == ["2026-05-04", "2025-12-31"]
        # German decimal number parsed cleanly to Float64
        assert page[c2] == [12.5, 1234.56]
        # Auto column inferred as Int64
        assert page[c3] == [42, 7]
        # Other untouched column stayed Text
        assert page[c4] == ["Hallo", "Welt"]


@pytest.mark.parametrize("mem_mode", ["eco", "turbo"])
def test_mixed_column_types_auto_eol_gang1_and_gang2_parity(
    tmp_path: Path, mem_mode: MemoryMode
) -> None:
    """Explicit Gang-1 (turbo, line_terminator='auto') & Gang-2 (eco) parity on mixed types."""
    csv_file = tmp_path / "mixed_parity.csv"
    csv_file.write_bytes(
        b"plz;datum;betrag;anzahl;notiz\n"
        b"01067;04.05.2026;12,50;0042;Hallo\n"
        b"00099;31.12.2025;1.234,56;0007;Welt\n"
    )

    cfg = CsvImportConfig(
        path=csv_file,
        encoding="utf-8",
        delimiter=";",
        quote_char='"',
        line_terminator="auto",
        has_header=True,
        all_as_text=False,
        column_types={0: "text", 1: "date_dmy", 2: "number", 4: "text"},
        import_date_target_format="YYYY-MM-DD",
    )

    with CsvEngine(temp_root=tmp_path / f"temp_{mem_mode}", memory_mode=mem_mode) as engine:
        snap = engine.load_csv(cfg)
        if mem_mode == "turbo":
            assert "(Turbo)" in snap.description

        assert [c.dtype for c in snap.columns] == [
            pl.String,
            pl.String,
            pl.Float64,
            pl.Int64,
            pl.String,
        ]
        page = engine.fetch_page(0, 2)
        c0, c1, c2, c3, c4 = [c.col_id for c in snap.columns]
        assert page[c0] == ["01067", "00099"]
        assert page[c1] == ["2026-05-04", "2025-12-31"]
        assert page[c2] == [12.5, 1234.56]
        assert page[c3] == [42, 7]
        assert page[c4] == ["Hallo", "Welt"]


@pytest.mark.parametrize("mem_mode", ["eco", "turbo"])
def test_unparsable_text_preserved_in_numeric_columns_preview_sort_filter_export(
    qtbot, tmp_path: Path, mem_mode: MemoryMode
) -> None:
    """Unparsable cells like 'zwei' stay as text while the column remains numeric & sorts right."""
    csv_file = tmp_path / "unparsable_nums.csv"
    csv_file.write_bytes(
        b"id;menge;preis;gewicht\n"
        b"001;10;12,50;3,5\n"
        b"002;zwei;k.A.;n/a\n"
        b"003;2;1.234,56;0,5\n"
        b"004;;;-1,25\n"
    )

    with CsvEngine(temp_root=tmp_path / f"temp_{mem_mode}", memory_mode=mem_mode) as engine:
        # 1. Import wizard preview keeps 'zwei', 'k.A.', 'n/a' intact while formatting valid nums
        wiz = ImportWizardDialog(engine, csv_file)
        qtbot.addWidget(wiz)
        _select_combo_data(wiz.column_type_combo_for(1), "integer")
        _select_combo_data(wiz.column_type_combo_for(2), "number")
        _select_combo_data(wiz.column_type_combo_for(3), "float")

        assert wiz.preview_table.item(0, 1).text() == "10"
        assert wiz.preview_table.item(1, 1).text() == "zwei"
        assert wiz.preview_table.item(3, 1).text() == ""
        assert wiz.preview_table.item(0, 2).text() == "12.5"
        assert wiz.preview_table.item(1, 2).text() == "k.A."
        assert wiz.preview_table.item(1, 3).text() == "n/a"
        wiz.close()

        # 2. Import with line_terminator='auto' so turbo exercises Gang 1 and eco exercises Gang 2
        cfg = CsvImportConfig(
            path=csv_file,
            encoding="utf-8",
            delimiter=";",
            quote_char='"',
            line_terminator="auto",
            has_header=True,
            all_as_text=False,
            column_types={0: "text", 1: "integer", 2: "number", 3: "float"},
        )
        snap = engine.load_csv(cfg)
        if mem_mode == "turbo":
            assert "(Turbo)" in snap.description

        # Columns remain true numeric types (Int64 / Float64)
        assert [c.dtype for c in snap.columns] == [
            pl.String,
            pl.Int64,
            pl.Float64,
            pl.Float64,
        ]
        c0, c1, c2, c3 = [c.col_id for c in snap.columns]
        page = engine.fetch_page(0, 4)
        assert page[c0] == ["001", "002", "003", "004"]
        assert page[c1] == [10, "zwei", 2, None]
        assert page[c2] == [12.5, "k.A.", 1234.56, None]
        assert page[c3] == [3.5, "n/a", 0.5, -1.25]

        # 3. Sorting on 'menge' still sorts numerically (2 before 10), text/empty last
        engine.apply_filters_and_sort([], [SortSpec(col_id=c1, descending=False, nulls_last=True)])
        sorted_menge = engine.fetch_page(0, 4, [c1])[c1]
        assert sorted_menge[:2] == [2, 10]
        assert set(sorted_menge[2:]) == {"zwei", None}

        # 4. Filtering for 'zwei' finds the preserved text cell
        snap_filt = engine.apply_filters_and_sort(
            [FilterCondition(col_id=c1, op="equals", value="zwei")], []
        )
        assert snap_filt.visible_rows == 1
        assert engine.fetch_page(0, 1, [c0, c1]) == {c0: ["002"], c1: ["zwei"]}

        # 5. Export preserves both parsed numbers and unparsable text cells losslessly
        out_csv = tmp_path / f"exported_{mem_mode}.csv"
        engine.export_csv(
            CsvExportConfig(
                path=out_csv,
                encoding="utf-8",
                delimiter=";",
                quote_char='"',
                line_terminator="\n",
                include_header=True,
            ),
            only_visible=False,
        )
        exported_lines = out_csv.read_text(encoding="utf-8").splitlines()
        assert exported_lines == [
            "id;menge;preis;gewicht",
            "001;10;12.5;3.5",
            "002;zwei;k.A.;n/a",
            "003;2;1234.56;0.5",
            "004;;;-1.25",
        ]


@pytest.mark.parametrize("mem_mode", ["eco", "turbo"])
def test_unparsable_numeric_threshold_widens_losslessly_across_batches(
    tmp_path: Path, mem_mode: MemoryMode
) -> None:
    """Exceeding unparsable_overlay_limit widens the column to String without losing prior rows."""
    csv_file = tmp_path / "many_unparsable.csv"
    csv_file.write_bytes(
        b"nr;val\n"
        b"1;10\n"
        b"2;zwei\n"
        b"3;20\n"
        b"4;drei\n"
        b"5;30,5\n"
        b"6;vier\n"
        b"7;40\n"
        b"8;fuenf\n"
    )
    cfg = CsvImportConfig(
        path=csv_file,
        encoding="utf-8",
        delimiter=";",
        quote_char='"',
        line_terminator="auto",
        has_header=True,
        all_as_text=False,
        column_types={0: "integer", 1: "number"},
    )
    overrides: dict[str, dict[int, str]] = {}
    with TempStore(temp_root=tmp_path / f"store_{mem_mode}", memory_mode=mem_mode) as store:
        snap = import_csv_to_ipc(
            cfg,
            store,
            batch_size=4,
            memory_mode=mem_mode,
            unparsable_overrides_out=overrides,
            unparsable_overlay_limit=3,
        )
        # 4 unparsable cells > limit 3 -> column 1 widened to String, overlay freed
        assert snap.columns[0].dtype == pl.Int64
        assert snap.columns[1].dtype == pl.String
        assert "c1" not in overrides

        reader = store.open_reader(snap.columns[1].ipc_path)
        all_vals: list[object] = []
        for b_idx in range(reader.num_record_batches):
            all_vals.extend(reader.get_batch(b_idx).column(1).to_pylist())
        assert all_vals == ["10", "zwei", "20", "drei", "30.5", "vier", "40", "fuenf"]
