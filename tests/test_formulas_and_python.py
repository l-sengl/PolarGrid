"""Phase 6 tests: Calc formulas, 1M-row vectorized Auto-Fill, Polars/Python eval & UI."""

from __future__ import annotations

import time
from pathlib import Path

import pyarrow as pa
import pyarrow.ipc as pa_ipc
import pytest
from PySide6.QtCore import QItemSelection, QItemSelectionModel, QThreadPool

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.formulas import FormulaCompiler
from csv_editor.engine.types import (
    BATCH_SIZE,
    ColumnRef,
    CsvExportConfig,
    CsvImportConfig,
    FilterCondition,
    TableSnapshot,
)
from csv_editor.ui.dialogs.python_calc import PythonCalcDialog
from csv_editor.ui.main_window import MainWindow


def _write_calc_csv(path: Path) -> Path:
    rows = [
        "name;netto;tax;out",
        "  alice  ;120;0.19;",
        "bob;40;0.19;",
        "charlie;200;0.19;",
        "dana;10;0.19;",
        "eve;80;0.19;",
    ]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Single-Cell Calc Formulas (English & German) + Range Aggregates
# ---------------------------------------------------------------------------


def test_single_cell_calc_formulas_german_and_english_and_ranges(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    csv_path = _write_calc_csv(tmp_csv_dir / "calc.csv")
    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";"))
        _c_name, _c_netto, _c_tax, c_out = (c.col_id for c in snap0.columns)

        # German WENN + RUNDEN + German decimal comma (1,19) + semicolon arg separator
        f1 = "=WENN(B1>100; RUNDEN(B1*1,19; 2); 0)"
        engine.set_cells([(0, c_out, f1)])
        assert engine.fetch_page(0, 1, [c_out])[c_out] == [142.8]
        assert engine.get_cell_formula(0, c_out) == f1

        # German VERKETTEN + GLÄTTEN + GROSS + &
        engine.set_cells([(1, c_out, '=VERKETTEN(GROSS(GLÄTTEN(A1)); "-"; B2)')])
        assert engine.fetch_page(1, 1, [c_out])[c_out] == ["ALICE-40"]

        # String functions: LINKS / RECHTS / TEIL / LÄNGE / ERSETZEN & `&`
        engine.set_cells([(2, c_out, '=LINKS(A3; 4) & "_" & LÄNGE(A3)')])
        assert engine.fetch_page(2, 1, [c_out])[c_out] == ["char_7"]

        # Range aggregates: SUMME(B1:B5), MITTELWERT(B:B), ANZAHL(B:B)
        engine.set_cells([(3, c_out, "=SUMME(B1:B5)")])
        assert engine.fetch_page(3, 1, [c_out])[c_out] == [450]

        engine.set_cells([(4, c_out, "=MITTELWERT(B:B)")])
        assert engine.fetch_page(4, 1, [c_out])[c_out] == [90]

        # Undo restores previous value and clears cached formula
        engine.undo()
        assert engine.get_cell_formula(4, c_out) is None

        # CSV export writes computed result values (never raw `=...` strings)
        exp_path = tmp_csv_dir / "calc_out.csv"
        engine.export_csv(CsvExportConfig(path=exp_path, delimiter=";", line_terminator="\n"))
        lines = exp_path.read_text(encoding="utf-8").splitlines()
        assert lines[1].endswith(";142.8")
        assert lines[2].endswith(";ALICE-40")
        assert lines[4].endswith(";450")


# ---------------------------------------------------------------------------
# 1,000,000-Row Vectorized Formula Auto-Fill (FormulaCompiler -> Polars Expr)
# ---------------------------------------------------------------------------


def test_one_million_rows_vectorized_formula_autofill_and_export(
    tmp_path: Path,
) -> None:
    """Verify 1M-row vectorized Auto-Fill runs fast in bounded memory via FormulaCompiler."""
    import polars as pl

    total_rows = 1_000_000
    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        # Build a 1M-row Arrow IPC base file directly in 65k batches (< 0.1s)
        ipc_path = engine._temp_store.next_path("base", ".arrow")
        schema = pa.schema(
            [
                pa.field("id", pa.int64()),
                pa.field("price", pa.int64()),
                pa.field("gross", pa.float64()),
            ]
        )
        out = pa.OSFile(str(ipc_path), "wb")
        try:
            writer = pa_ipc.new_file(out, schema, options=pa_ipc.IpcWriteOptions(compression=None))
            pos = 0
            while pos < total_rows:
                take = min(BATCH_SIZE, total_rows - pos)
                ids = pa.array(range(pos, pos + take), type=pa.int64())
                prices = pa.array([(pos + i) % 100 for i in range(take)], type=pa.int64())
                gross = pa.array([None] * take, type=pa.float64())
                writer.write_batch(pa.RecordBatch.from_arrays([ids, prices, gross], schema=schema))
                pos += take
            writer.close()
        finally:
            out.close()

        cols = (
            ColumnRef("c0", "id", ipc_path, "id", pl.Int64()),
            ColumnRef("c1", "price", ipc_path, "price", pl.Int64()),
            ColumnRef("c2", "gross", ipc_path, "gross", pl.Float64()),
        )
        snap0 = TableSnapshot(
            description="1M synthetic",
            physical_row_count=total_rows,
            columns=cols,
            base_row_ids_path=None,
            total_rows=total_rows,
            view_row_ids_path=None,
            visible_rows=total_rows,
        )
        engine._push_snapshot(snap0)

        # Enter German Calc formula in row 0 of `gross` (col C)
        formula = "=WENN(B1>50; RUNDEN(B1*1.19; 2); 0)"
        engine.set_cells([(0, "c2", formula)])

        # Verify FormulaCompiler compiles this into a native Polars expression
        compiler = FormulaCompiler(
            engine.current_snapshot,
            engine._get_overlay_for(engine.current_snapshot),
            engine._temp_store,
        )
        compiled = compiler.try_compile(formula, source_row=0)
        assert compiled is not None
        assert compiled.referenced_col_ids == ("c1",)

        # Auto-fill down across all 1,000,000 rows!
        t0 = time.perf_counter()
        snap_filled = engine.auto_fill(
            source_rows=slice(0, 1),
            target_rows=slice(0, total_rows),
            col_ids=["c2"],
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < 10.0  # typically ~0.3-1.0s

        # Promoted to sidecar IPC, overlay empty
        assert snap_filled.columns[2].ipc_path != ipc_path
        assert engine._get_overlay_for(snap_filled).col_edit_count("c2") == 0

        # Spot-check values: price=50 -> 0, price=51 -> round(51*1.19, 2) = 60.69
        sample = engine.fetch_page(49, 4, ["c1", "c2"])
        assert sample["c1"] == [49, 50, 51, 52]
        assert sample["c2"] == pytest.approx([0.0, 0.0, 60.69, 61.88])

        # Check end of 1M rows (row 999,999 has price=99 -> round(99*1.19, 2) = 117.81)
        tail = engine.fetch_page(999_998, 2, ["c1", "c2"])
        assert tail["c1"] == [98, 99]
        assert tail["c2"] == pytest.approx([116.62, 117.81])


# ---------------------------------------------------------------------------
# Linear Numeric Series & Constant Auto-Fill
# ---------------------------------------------------------------------------


def test_autofill_numeric_series_and_constant(tmp_csv_dir: Path, tmp_path: Path) -> None:
    csv_path = tmp_csv_dir / "series.csv"
    csv_path.write_text("n;tag\n1;X\n3;\n;\n;\n;\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";"))
        c_n, c_tag = (c.col_id for c in snap0.columns)

        # Linear numeric series: [1, 3] -> [1, 3, 5, 7, 9]
        engine.auto_fill(source_rows=slice(0, 2), target_rows=slice(0, 5), col_ids=[c_n])
        assert engine.fetch_page(0, 5, [c_n])[c_n] == [1, 3, 5, 7, 9]

        # Constant fill: ["X"] -> ["X", "X", "X", "X", "X"]
        engine.auto_fill(source_rows=slice(0, 1), target_rows=slice(0, 5), col_ids=[c_tag])
        assert engine.fetch_page(0, 5, [c_tag])[c_tag] == ["X"] * 5


# ---------------------------------------------------------------------------
# Polars & Python Column Expressions (Preview, Apply, Only Visible, Export)
# ---------------------------------------------------------------------------


def test_polars_and_python_column_expressions_preview_apply_and_export(
    tmp_csv_dir: Path, tmp_path: Path
) -> None:
    csv_path = _write_calc_csv(tmp_csv_dir / "expr.csv")
    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap0 = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";"))
        c_name, c_netto, _c_tax, _c_out = (c.col_id for c in snap0.columns)

        # 1. Polars expression preview & new column
        prev_pl = engine.preview_expression('(c("netto") * 1.19).round(2)', mode="polars")
        assert len(prev_pl) == 5
        assert prev_pl[0][1] == pytest.approx(142.8)

        snap_pl = engine.apply_expression_column(
            target_col_name="brutto",
            overwrite_col_id=None,
            expr_text='(c("netto") * 1.19).round(2)',
            mode="polars",
        )
        assert snap_pl.columns[-1].name == "brutto"
        brutto_cid = snap_pl.columns[-1].col_id
        assert engine.fetch_page(0, 5, [brutto_cid])[brutto_cid] == pytest.approx(
            [142.8, 47.6, 238.0, 11.9, 95.2]
        )

        # 2. Python expression with safe row error handling
        prev_py = engine.preview_expression(
            'f"{row[\'name\'].strip().upper()}_{B}"',
            mode="python",
            source_col_id=c_name,
        )
        assert prev_py[0][1] == "ALICE_120"
        assert prev_py[1][1] == "BOB_40"

        snap_py = engine.apply_expression_column(
            target_col_name="label",
            overwrite_col_id=None,
            expr_text='f"{row[\'name\'].strip().upper()}_{B}"',
            mode="python",
        )
        label_cid = snap_py.columns[-1].col_id
        assert engine.fetch_page(0, 2, [label_cid])[label_cid] == ["ALICE_120", "BOB_40"]

        # Row error in Python expression -> "#FEHLER" instead of crash
        err_prev = engine.preview_expression("1 / (B - 40)", mode="python")
        assert err_prev[1][1] == "#FEHLER"

        # 3. Overwrite column with only_visible=True while filtered
        engine.apply_filters_and_sort(
            [FilterCondition(col_id=c_netto, op="gt", value="100")],
            [],
        )
        engine.apply_expression_column(
            target_col_name="netto",
            overwrite_col_id=c_netto,
            expr_text='c("netto") * 10',
            mode="polars",
            only_visible=True,
        )
        engine.apply_filters_and_sort([], [])
        # Only rows > 100 (120, 200) were multiplied by 10; 40, 10, 80 stayed untouched!
        assert engine.fetch_page(0, 5, [c_netto])[c_netto] == [1200, 40, 2000, 10, 80]

        # Export CSV and verify computed columns are written as values
        exp = tmp_csv_dir / "expr_export.csv"
        engine.export_csv(CsvExportConfig(path=exp, delimiter=";", line_terminator="\n"))
        exported = exp.read_text(encoding="utf-8").splitlines()
        assert "brutto" in exported[0] and "label" in exported[0]
        assert "142.8;ALICE_120" in exported[1]


# ---------------------------------------------------------------------------
# UI Tests: FormulaBar, PythonCalcDialog & Fill Handle Double-Click
# ---------------------------------------------------------------------------


def test_formula_bar_python_calc_dialog_and_fill_handle_ui(
    qtbot, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    csv_path = _write_calc_csv(tmp_csv_dir / "ui_p6.csv")

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";"))
        _c_name, _c_netto, _c_tax, c_out = (c.col_id for c in snap.columns)

        # 1. PythonCalcDialog live 20-row preview + error handling
        dlg = PythonCalcDialog(engine, snap.columns, initial_mode="polars")
        qtbot.addWidget(dlg)
        dlg.expr_edit.setText('c("netto") * 2')
        dlg.refresh_preview()
        assert dlg.apply_btn.isEnabled()
        assert dlg.error_label.text() == ""
        assert dlg.preview_table.rowCount() == 5
        assert dlg.preview_table.item(0, 1).text() == "240"

        # Invalid expression disables Apply and displays clear error
        dlg.expr_edit.setText('c("DOES_NOT_EXIST") * 2')
        dlg.refresh_preview()
        assert not dlg.apply_btn.isEnabled()
        assert "Fehler" in dlg.error_label.text()

        # 2. MainWindow FormulaBar + Fill Handle double-click auto-fill
        win = MainWindow(engine=engine)
        qtbot.addWidget(win)
        win.table_model.set_snapshot(snap)
        win.show()
        qtbot.waitUntil(lambda: 0 in win.table_model.cached_page_indices, timeout=3000)

        # Select cell (0, 3) = D1 and enter formula via FormulaBar
        win.table_view.setCurrentIndex(win.table_model.index(0, 3))
        assert win.formula_bar.address_label.text() == "D1"
        win.formula_bar.input_edit.setText("=B1*2")
        win.formula_bar.apply_btn.click()

        assert engine.fetch_page(0, 1, [c_out])[c_out] == [240]
        assert engine.get_cell_formula(0, c_out) == "=B1*2"
        assert win.formula_bar.input_edit.text() == "=B1*2"

        # Double-click fill handle on D1 -> auto-fills down to row 4 (adjacent column C is full)
        win.table_view.selectionModel().select(
            QItemSelection(win.table_model.index(0, 3), win.table_model.index(0, 3)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        assert win.table_view.auto_fill_down_from_selection() is True
        assert engine.fetch_page(0, 5, [c_out])[c_out] == [240, 80, 400, 20, 160]

        win.close()
        QThreadPool.globalInstance().waitForDone(2000)
