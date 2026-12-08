"""Phase 3 pytest-qt tests: SpreadsheetTableView, keyboard nav, TSV clipboard, menus & freeze."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QItemSelection, QItemSelectionModel, QPoint, Qt, QThreadPool
from PySide6.QtWidgets import QApplication, QInputDialog, QLineEdit, QMessageBox

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.types import CsvImportConfig
from csv_editor.ui.main_window import MainWindow
from csv_editor.ui.table_model import VirtualCsvTableModel
from csv_editor.ui.table_view import (
    COPY_ROW_WARNING_THRESHOLD,
    SpreadsheetTableView,
    format_tsv,
    parse_tsv,
)


def _create_sample_csv(path: Path, rows: int = 8) -> Path:
    lines = ["id;name;city;note"]
    for i in range(rows):
        lines.append(f"{i};Name_{i};City_{i};Note_{i}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _wait_for_page0(qtbot, model: VirtualCsvTableModel) -> None:
    qtbot.waitUntil(lambda: 0 in model.cached_page_indices, timeout=3000)


# ---------------------------------------------------------------------------
# RFC-4180 TSV Helpers
# ---------------------------------------------------------------------------


def test_tsv_roundtrip_with_multiline_and_quotes() -> None:
    rows = [
        ["plain", "line1\nline2", '24" Monitor'],
        ["a\tb", "", None],
    ]
    tsv = format_tsv(rows)
    parsed = parse_tsv(tsv)
    assert parsed == [
        ["plain", "line1\nline2", '24" Monitor'],
        ["a\tb", "", ""],
    ]


# ---------------------------------------------------------------------------
# Keyboard Navigation, Direct Editing, Delete/Backspace, Ctrl+Enter
# ---------------------------------------------------------------------------


def test_keyboard_navigation_f2_delete_and_ctrl_enter(
    qtbot, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    csv_path = _create_sample_csv(tmp_csv_dir / "nav.csv", rows=6)

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        model = VirtualCsvTableModel(engine, debounce_ms=0)
        view = SpreadsheetTableView(engine)
        qtbot.addWidget(view)
        view.setModel(model)
        model.set_snapshot(snap)
        view.show()
        _wait_for_page0(qtbot, model)

        # Start at (0, 0), Tab moves right to (0, 1), Enter moves down to (1, 1)
        view.setCurrentIndex(model.index(0, 0))
        qtbot.keyClick(view, Qt.Key.Key_Tab)
        assert view.currentIndex() == model.index(0, 1)

        qtbot.keyClick(view, Qt.Key.Key_Return)
        assert view.currentIndex() == model.index(1, 1)

        qtbot.keyClick(view, Qt.Key.Key_Backtab)
        assert view.currentIndex() == model.index(1, 0)

        # F2 opens inline editor on (1, 0) and committing edits the engine
        qtbot.keyClick(view, Qt.Key.Key_F2)
        editor = [w for w in view.viewport().findChildren(QLineEdit) if w.isVisible()][-1]
        editor.setText("EDITED_F2")
        qtbot.keyClick(editor, Qt.Key.Key_Return)
        QApplication.processEvents()
        assert engine.fetch_page(1, 1, [snap.columns[0].col_id])[snap.columns[0].col_id] == [
            "EDITED_F2"
        ]

        # Select rectangular block rows 2..4, cols 1..2 and press Delete -> clears all 6 cells
        from PySide6.QtCore import QItemSelection

        sel = view.selectionModel()
        sel.setCurrentIndex(model.index(2, 1), QItemSelectionModel.SelectionFlag.NoUpdate)
        sel.select(
            QItemSelection(model.index(2, 1), model.index(4, 2)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        qtbot.keyClick(view, Qt.Key.Key_Delete)

        page = engine.fetch_page(2, 3, [snap.columns[1].col_id, snap.columns[2].col_id])
        assert page[snap.columns[1].col_id] == ["", "", ""]
        assert page[snap.columns[2].col_id] == ["", "", ""]

        # Keep same 3x2 selection, open editor via F2, type value + Ctrl+Enter -> fills all 6 cells!
        sel.setCurrentIndex(model.index(2, 1), QItemSelectionModel.SelectionFlag.NoUpdate)
        sel.select(
            QItemSelection(model.index(2, 1), model.index(4, 2)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        qtbot.keyClick(view, Qt.Key.Key_F2)
        editor2 = [w for w in view.viewport().findChildren(QLineEdit) if w.isVisible()][-1]
        editor2.setText("CTRL_ENTER_ALL")
        qtbot.keyClick(editor2, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        QApplication.processEvents()

        page_after = engine.fetch_page(2, 3, [snap.columns[1].col_id, snap.columns[2].col_id])
        assert page_after[snap.columns[1].col_id] == ["CTRL_ENTER_ALL"] * 3
        assert page_after[snap.columns[2].col_id] == ["CTRL_ENTER_ALL"] * 3

        view.close()
        QThreadPool.globalInstance().waitForDone(2000)

# ---------------------------------------------------------------------------
# RFC-4180 TSV Clipboard (Ctrl+C / Ctrl+V / Ctrl+X & >200k Warning)
# ---------------------------------------------------------------------------


def test_clipboard_copy_paste_cut_multiline_calc_tsv(
    qtbot, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    csv_path = _create_sample_csv(tmp_csv_dir / "clip.csv", rows=4)

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        model = VirtualCsvTableModel(engine, debounce_ms=0)
        view = SpreadsheetTableView(engine)
        qtbot.addWidget(view)
        view.setModel(model)
        model.set_snapshot(snap)
        view.show()
        _wait_for_page0(qtbot, model)

        # Paste multi-line Calc TSV starting at row 2, col 1 (extends past 4 rows -> 5 rows)
        calc_tsv = '"Multi\nLine Cell"\t"Say ""Hi"""\nRow3Val\tEnd3\nGrownRow\tEnd4\n'
        QApplication.clipboard().setText(calc_tsv)
        view.setCurrentIndex(model.index(2, 1))
        assert view.paste_from_clipboard()

        assert engine.current_snapshot.visible_rows == 5
        c1, c2 = snap.columns[1].col_id, snap.columns[2].col_id
        pasted = engine.fetch_page(2, 3, [c1, c2])
        assert pasted[c1] == ["Multi\nLine Cell", "Row3Val", "GrownRow"]
        assert pasted[c2] == ['Say "Hi"', "End3", "End4"]

        # Copy those 2 rows (rows 2..3, cols 1..2) back to clipboard and verify RFC-4180 TSV
        from PySide6.QtCore import QItemSelection

        view.selectionModel().select(
            QItemSelection(model.index(2, 1), model.index(3, 2)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        assert view.copy_selection()
        copied = QApplication.clipboard().text()
        assert parse_tsv(copied) == [
            ["Multi\nLine Cell", 'Say "Hi"'],
            ["Row3Val", "End3"],
        ]

        # Cut row 0 cols 0..1 -> copies to clipboard AND clears cells
        view.selectionModel().select(
            QItemSelection(model.index(0, 0), model.index(0, 1)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        assert view.cut_selection()
        assert parse_tsv(QApplication.clipboard().text()) == [["0", "Name_0"]]
        row0 = engine.fetch_page(0, 1, [snap.columns[0].col_id, c1])
        assert row0[snap.columns[0].col_id] == [""]
        assert row0[c1] == [""]

        QThreadPool.globalInstance().waitForDone(2000)


def test_copy_warning_over_200k_rows(
    qtbot, monkeypatch, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    csv_path = _create_sample_csv(tmp_csv_dir / "warn.csv", rows=10)

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";"))
        model = VirtualCsvTableModel(engine, debounce_ms=0)
        view = SpreadsheetTableView(engine)
        qtbot.addWidget(view)
        view.setModel(model)
        model.set_snapshot(snap)
        view.show()
        _wait_for_page0(qtbot, model)

        # Lower threshold in module for fast test while verifying exact warning logic
        import csv_editor.ui.table_view as tv_mod

        assert COPY_ROW_WARNING_THRESHOLD == 200_000
        monkeypatch.setattr(tv_mod, "COPY_ROW_WARNING_THRESHOLD", 5)

        asked: list[str] = []

        def _fake_question(_parent, _title, text, *_args, **_kwargs):
            asked.append(text)
            return QMessageBox.StandardButton.No

        monkeypatch.setattr(QMessageBox, "question", _fake_question)

        from PySide6.QtCore import QItemSelection

        QApplication.clipboard().setText("UNCHANGED")
        view.selectionModel().select(
            QItemSelection(model.index(0, 0), model.index(7, 1)),  # 8 rows > 5
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        assert view.copy_selection() is False
        assert len(asked) == 1
        assert QApplication.clipboard().text() == "UNCHANGED"

        QThreadPool.globalInstance().waitForDone(2000)


# ---------------------------------------------------------------------------
# Frozen Columns, Hide/Show, Column & Row Header Actions, MainWindow Integration
# ---------------------------------------------------------------------------


def test_frozen_columns_hide_show_and_header_actions(
    qtbot, monkeypatch, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    csv_path = _create_sample_csv(tmp_csv_dir / "freeze.csv", rows=50)

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        win = MainWindow(engine=engine)
        qtbot.addWidget(win)
        win.table_model.set_snapshot(snap)
        win.show()
        _wait_for_page0(qtbot, win.table_model)

        view = win.table_view
        assert isinstance(view, SpreadsheetTableView)
        assert view.frozen_column_count == 0
        assert not view.frozen_view.isVisible()

        # Freeze first 2 columns
        view.freeze_columns(2)
        assert view.frozen_column_count == 2
        assert view.frozen_view.isVisible()
        assert not view.frozen_view.isColumnHidden(0)
        assert not view.frozen_view.isColumnHidden(1)
        assert view.frozen_view.isColumnHidden(2)
        assert view.frozen_view.isColumnHidden(3)

        # Vertical scrollbar stays synchronized between main view and frozen overlay
        view.verticalScrollBar().setValue(120)
        assert view.frozen_view.verticalScrollBar().value() == view.verticalScrollBar().value()

        # Hide column 2 and then show all columns
        view.hide_column(2)
        assert view.isColumnHidden(2)
        assert 2 in view.hidden_columns
        view.show_all_columns()
        assert not view.isColumnHidden(2)
        assert len(view.hidden_columns) == 0

        # Unfreeze hides overlay again
        view.unfreeze_columns()
        assert view.frozen_column_count == 0
        assert not view.frozen_view.isVisible()

        # Column rename / insert / delete via interactive helpers (mocked QInputDialog)
        monkeypatch.setattr(QInputDialog, "getText", lambda *_a, **_k: ("Renamed_Name", True))
        view.rename_column_interactive(1)
        assert engine.current_snapshot.columns[1].name == "Renamed_Name"
        assert win.action_undo.isEnabled()

        monkeypatch.setattr(QInputDialog, "getText", lambda *_a, **_k: ("Extra_Col", True))
        view.insert_column_interactive(2)
        assert [c.name for c in engine.current_snapshot.columns] == [
            "id",
            "Renamed_Name",
            "Extra_Col",
            "city",
            "note",
        ]

        view.delete_column_at(2)
        assert len(engine.current_snapshot.columns) == 4

        # Row insert & delete via interactive helpers
        monkeypatch.setattr(QInputDialog, "getInt", lambda *_a, **_k: (3, True))
        view.insert_rows_interactive(1)
        assert engine.current_snapshot.visible_rows == 53

        from PySide6.QtCore import QItemSelection

        view.selectionModel().select(
            QItemSelection(win.table_model.index(1, 0), win.table_model.index(3, 0)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        view.delete_selected_rows()
        assert engine.current_snapshot.visible_rows == 50

        win.close()
        QThreadPool.globalInstance().waitForDone(2000)


def test_libreoffice_ctrl_arrow_and_ctrl_shift_arrow_selection(
    qtbot, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Verify LibreOffice Calc Ctrl+Arrow block jumps and Ctrl+Shift+Arrow range selection."""
    csv_path = tmp_csv_dir / "blocks.csv"
    # Grid (8 rows x 5 cols):
    # Row 0: a0 ; b0 ; c0 ;    ; e0
    # Row 1: a1 ; b1 ; c1 ;    ; e1
    # Row 2: a2 ; b2 ; c2 ;    ;
    # Row 3:    ;    ;    ;    ;
    # Row 4:    ;    ;    ;    ;
    # Row 5: a5 ; b5 ;    ;    ;
    # Row 6: a6 ; b6 ;    ;    ;
    # Row 7:    ;    ;    ;    ;
    csv_path.write_text(
        "\n".join(
            [
                "c0;c1;c2;c3;c4",
                "a0;b0;c0;;e0",
                "a1;b1;c1;;e1",
                "a2;b2;c2;;",
                ";;;;",
                ";;;;",
                "a5;b5;;;",
                "a6;b6;;;",
                ";;;;",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        model = VirtualCsvTableModel(engine, debounce_ms=0)
        view = SpreadsheetTableView(engine)
        qtbot.addWidget(view)
        view.setModel(model)
        model.set_snapshot(snap)
        view.show()
        _wait_for_page0(qtbot, model)

        ctrl = Qt.KeyboardModifier.ControlModifier
        ctrl_shift = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier

        # Start at (0, 0): Ctrl+Down -> last filled in first block (2, 0)
        view.setCurrentIndex(model.index(0, 0))
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl)
        assert view.currentIndex() == model.index(2, 0)

        # Ctrl+Down again -> jumps across empty rows 3..4 to next filled cell (5, 0)
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl)
        assert view.currentIndex() == model.index(5, 0)

        # Ctrl+Down again -> last filled in second block (6, 0)
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl)
        assert view.currentIndex() == model.index(6, 0)

        # Ctrl+Down again -> hits bottom edge (7, 0)
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl)
        assert view.currentIndex() == model.index(7, 0)

        # Ctrl+Up from empty (7, 0) -> jumps up to filled (6, 0), (5, 0), (2, 0), (0, 0)
        qtbot.keyClick(view, Qt.Key.Key_Up, ctrl)
        assert view.currentIndex() == model.index(6, 0)
        qtbot.keyClick(view, Qt.Key.Key_Up, ctrl)
        assert view.currentIndex() == model.index(5, 0)
        qtbot.keyClick(view, Qt.Key.Key_Up, ctrl)
        assert view.currentIndex() == model.index(2, 0)
        qtbot.keyClick(view, Qt.Key.Key_Up, ctrl)
        assert view.currentIndex() == model.index(0, 0)

        # Horizontal: (0, 0) -> Ctrl+Right -> (0, 2) -> Ctrl+Right -> (0, 4) -> Ctrl+Left -> (0, 2)
        qtbot.keyClick(view, Qt.Key.Key_Right, ctrl)
        assert view.currentIndex() == model.index(0, 2)
        qtbot.keyClick(view, Qt.Key.Key_Right, ctrl)
        assert view.currentIndex() == model.index(0, 4)
        qtbot.keyClick(view, Qt.Key.Key_Left, ctrl)
        assert view.currentIndex() == model.index(0, 2)
        qtbot.keyClick(view, Qt.Key.Key_Left, ctrl)
        assert view.currentIndex() == model.index(0, 0)

        # Ctrl+Shift+Down then Ctrl+Shift+Right from (0, 0) -> selects exact 3x3 block (0..2, 0..2)
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl_shift)
        assert view.currentIndex() == model.index(2, 0)
        qtbot.keyClick(view, Qt.Key.Key_Right, ctrl_shift)
        assert view.currentIndex() == model.index(2, 2)

        ranges = view.selectionModel().selection()
        assert len(ranges) == 1
        assert ranges[0].top() == 0
        assert ranges[0].bottom() == 2
        assert ranges[0].left() == 0
        assert ranges[0].right() == 2

        view.close()
        QThreadPool.globalInstance().waitForDone(2000)

# ---------------------------------------------------------------------------
# LibreOffice Calc Ctrl+Arrow & Ctrl+Shift+Arrow Navigation / Selection
# ---------------------------------------------------------------------------


def test_ctrl_arrow_and_ctrl_shift_arrow_calc_behavior(
    qtbot, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Verify LibreOffice Calc jump & block-selection semantics across gaps and edges."""
    csv_path = tmp_csv_dir / "calc_nav.csv"
    # Grid (8 rows x 5 cols):
    # row 0: a0, b0, "", d0, e0
    # row 1: a1, b1, "", d1, e1
    # row 2: a2, b2, "", d2, e2
    # row 3: "", "", "", "", ""
    # row 4: "", "", "", "", ""
    # row 5: a5, b5, c5, d5, ""
    # row 6: a6, b6, c6, "", ""
    # row 7: "", "", "", "", ""
    csv_path.write_text(
        "\n".join(
            [
                "c0;c1;c2;c3;c4",
                "a0;b0;;d0;e0",
                "a1;b1;;d1;e1",
                "a2;b2;;d2;e2",
                ";;;;",
                ";;;;",
                "a5;b5;c5;d5;",
                "a6;b6;c6;;",
                ";;;;",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        model = VirtualCsvTableModel(engine, debounce_ms=0)
        view = SpreadsheetTableView(engine)
        qtbot.addWidget(view)
        view.setModel(model)
        model.set_snapshot(snap)
        view.show()
        _wait_for_page0(qtbot, model)

        ctrl = Qt.KeyboardModifier.ControlModifier
        ctrl_shift = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier

        # --- Vertical Ctrl+Down / Ctrl+Up ---
        view.setCurrentIndex(model.index(0, 0))
        # Filled block 0..2 -> jumps to last filled cell (2, 0)
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl)
        assert view.currentIndex() == model.index(2, 0)

        # Next cell (3, 0) is empty -> jumps across empty gap to next filled cell (5, 0)
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl)
        assert view.currentIndex() == model.index(5, 0)

        # Filled block 5..6 -> jumps to (6, 0)
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl)
        assert view.currentIndex() == model.index(6, 0)

        # Only empty cells below -> jumps to bottom edge (7, 0)
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl)
        assert view.currentIndex() == model.index(7, 0)

        # From empty (7, 0) Ctrl+Up -> jumps to first filled cell (6, 0)
        qtbot.keyClick(view, Qt.Key.Key_Up, ctrl)
        assert view.currentIndex() == model.index(6, 0)

        # From (6, 0) Ctrl+Up -> jumps to top of block (5, 0)
        qtbot.keyClick(view, Qt.Key.Key_Up, ctrl)
        assert view.currentIndex() == model.index(5, 0)

        # From (5, 0) Ctrl+Up -> jumps across gap to (2, 0)
        qtbot.keyClick(view, Qt.Key.Key_Up, ctrl)
        assert view.currentIndex() == model.index(2, 0)

        # --- Horizontal Ctrl+Right / Ctrl+Left ---
        view.setCurrentIndex(model.index(0, 0))
        # Filled 0..1 -> jumps to (0, 1)
        qtbot.keyClick(view, Qt.Key.Key_Right, ctrl)
        assert view.currentIndex() == model.index(0, 1)

        # Gap at col 2 -> jumps to (0, 3)
        qtbot.keyClick(view, Qt.Key.Key_Right, ctrl)
        assert view.currentIndex() == model.index(0, 3)

        # Filled 3..4 -> jumps to (0, 4)
        qtbot.keyClick(view, Qt.Key.Key_Right, ctrl)
        assert view.currentIndex() == model.index(0, 4)

        # Back left: (0, 4) -> (0, 3) -> (0, 1) -> (0, 0)
        qtbot.keyClick(view, Qt.Key.Key_Left, ctrl)
        assert view.currentIndex() == model.index(0, 3)
        qtbot.keyClick(view, Qt.Key.Key_Left, ctrl)
        assert view.currentIndex() == model.index(0, 1)

        # --- Ctrl+Shift+Arrow 2D block selection (anchor stays at (0, 0)!) ---
        view.setCurrentIndex(model.index(0, 0))
        qtbot.keyClick(view, Qt.Key.Key_Down, ctrl_shift)
        assert view.currentIndex() == model.index(2, 0)
        ranges = view.selectionModel().selection()
        assert len(ranges) == 1
        assert (ranges[0].top(), ranges[0].bottom(), ranges[0].left(), ranges[0].right()) == (
            0,
            2,
            0,
            0,
        )

        # Now Ctrl+Shift+Right -> extends selection to full 3x2 block (0..2, 0..1)!
        qtbot.keyClick(view, Qt.Key.Key_Right, ctrl_shift)
        assert view.currentIndex() == model.index(2, 1)
        ranges2 = view.selectionModel().selection()
        assert len(ranges2) == 1
        assert (ranges2[0].top(), ranges2[0].bottom(), ranges2[0].left(), ranges2[0].right()) == (
            0,
            2,
            0,
            1,
        )

        view.close()
        QThreadPool.globalInstance().waitForDone(2000)


def test_calc_shortcuts_rows_fill_autofilter_goto_and_alt_enter(
    qtbot, tmp_csv_dir: Path, tmp_path: Path
) -> None:
    """Verify Ctrl+-, Ctrl++, Ctrl+D/R, Alt+Down, Ctrl+A, Ctrl+Shift+Space, GoTo, Alt+Enter."""
    csv_path = tmp_csv_dir / "calc_shortcuts.csv"
    csv_path.write_text(
        "A;B;C\n10;x;p\n20;y;q\n30;z;r\n40;w;s\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";", all_as_text=True))
        model = VirtualCsvTableModel(engine, debounce_ms=0)
        view = SpreadsheetTableView(engine)
        qtbot.addWidget(view)
        view.setModel(model)
        model.set_snapshot(snap)
        view.show()
        _wait_for_page0(qtbot, model)

        ctrl = Qt.KeyboardModifier.ControlModifier
        ctrl_shift = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
        alt = Qt.KeyboardModifier.AltModifier

        # 1. Ctrl+D (Fill Down over rows 0..2 in col 0)
        sel = view.selectionModel()
        sel.select(
            QItemSelection(model.index(0, 0), model.index(2, 0)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        sel.setCurrentIndex(model.index(0, 0), QItemSelectionModel.SelectionFlag.NoUpdate)
        qtbot.keyClick(view, Qt.Key.Key_D, ctrl)
        _wait_for_page0(qtbot, model)
        assert [model.data(model.index(r, 0), Qt.ItemDataRole.DisplayRole) for r in range(3)] == [
            "10",
            "10",
            "10",
        ]

        # 2. Ctrl+R (Fill Right over cols 0..2 in row 0)
        sel.select(
            QItemSelection(model.index(0, 0), model.index(0, 2)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        sel.setCurrentIndex(model.index(0, 0), QItemSelectionModel.SelectionFlag.NoUpdate)
        qtbot.keyClick(view, Qt.Key.Key_R, ctrl)
        _wait_for_page0(qtbot, model)
        assert [model.data(model.index(0, c), Qt.ItemDataRole.DisplayRole) for c in range(3)] == [
            "10",
            "10",
            "10",
        ]

        # 3. Ctrl++ (Insert 2 rows above selection rows 1..2 -> total 6 rows)
        sel.select(
            QItemSelection(model.index(1, 0), model.index(2, 0)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        sel.setCurrentIndex(model.index(1, 0), QItemSelectionModel.SelectionFlag.NoUpdate)
        qtbot.keyClick(view, Qt.Key.Key_Plus, ctrl)
        _wait_for_page0(qtbot, model)
        assert model.data_row_count == 6

        # 4. Ctrl+- (Delete selected rows 1..2 -> back to 4 rows)
        sel.select(
            QItemSelection(model.index(1, 0), model.index(2, 0)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        sel.setCurrentIndex(model.index(1, 0), QItemSelectionModel.SelectionFlag.NoUpdate)
        qtbot.keyClick(view, Qt.Key.Key_Minus, ctrl)
        _wait_for_page0(qtbot, model)
        assert model.data_row_count == 4

        # 5. Alt+Down emits filter_requested for current column
        filter_cols: list[int] = []
        view.filter_requested.connect(filter_cols.append)
        view.setCurrentIndex(model.index(0, 2))
        qtbot.keyClick(view, Qt.Key.Key_Down, alt)
        assert filter_cols == [2]

        # 6. Ctrl+A and Ctrl+Shift+Space select entire table
        view.setCurrentIndex(model.index(0, 0))
        qtbot.keyClick(view, Qt.Key.Key_A, ctrl)
        assert len(sel.selectedIndexes()) == 12
        view.setCurrentIndex(model.index(1, 1))
        qtbot.keyClick(view, Qt.Key.Key_Space, ctrl_shift)
        assert len(sel.selectedIndexes()) == 12

        # 7. GoTo cell/row ("C4", "2", "$B$3")
        assert view.goto_cell_or_row("C4")
        assert view.currentIndex() == model.index(3, 2)
        assert view.goto_cell_or_row("2")
        assert view.currentIndex() == model.index(1, 2)
        assert view.goto_cell_or_row("$B$3")
        assert view.currentIndex() == model.index(2, 1)

        # 8. Alt+Enter inside cell editor inserts newline
        view.setCurrentIndex(model.index(3, 0))
        qtbot.keyClick(view, Qt.Key.Key_F2)
        QApplication.processEvents()
        editors = [w for w in view.findChildren(QLineEdit) if w.isVisible()]
        assert len(editors) == 1
        ed = editors[0]
        ed.setText("Zeile1")
        ed.setCursorPosition(len("Zeile1"))
        qtbot.keyClick(ed, Qt.Key.Key_Return, alt)
        ed.insert("Zeile2")
        qtbot.keyClick(ed, Qt.Key.Key_Return)
        QApplication.processEvents()
        assert model.data(model.index(3, 0), Qt.ItemDataRole.EditRole) == "Zeile1\nZeile2"

        # 9. Clicking column header selects exact column (0..rowCount-1) without sorting
        sort_cols: list[int] = []
        view.sort_requested.connect(sort_cols.append)
        hdr = view.horizontalHeader()
        col1_x = hdr.sectionViewportPosition(1) + 10
        col1_y = hdr.height() // 2
        click_pos = hdr.viewport().rect().topLeft() + QPoint(col1_x, col1_y)
        qtbot.mouseClick(hdr.viewport(), Qt.MouseButton.LeftButton, pos=click_pos)
        ranges_col = sel.selection()
        assert len(ranges_col) == 1
        assert (
            ranges_col[0].top(),
            ranges_col[0].bottom(),
            ranges_col[0].left(),
            ranges_col[0].right(),
        ) == (0, model.rowCount() - 1, 1, 1)
        assert sort_cols == []

        view.close()
        QThreadPool.globalInstance().waitForDone(2000)

