"""Tests for Phase 20: Number Display Format, Calc Alignment & DateFormatDialog Scrollbar Fix."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, QPointF, QSettings, Qt, QThreadPool
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QAbstractItemView, QApplication

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.types import (
    ColumnTypeConversionConfig,
    CsvImportConfig,
    DateConversionConfig,
    NumberDisplayFormat,
)
from csv_editor.ui.dialogs.date_format_dialog import DateFormatDialog
from csv_editor.ui.main_window import MainWindow
from csv_editor.ui.table_model import (
    VirtualCsvTableModel,
    format_number_display,
    format_number_edit,
)

ALIGN_LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
ALIGN_RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter


def _wait_page0(qtbot: Any, model: VirtualCsvTableModel) -> None:
    qtbot.waitUntil(lambda: 0 in model.cached_page_indices, timeout=3000)


# ---------------------------------------------------------------------------
# 1. Pure-Python Number Display & Edit Formatting
# ---------------------------------------------------------------------------


def test_format_number_display_all_four_modes_and_edge_cases() -> None:
    # Integers (positive, negative, small, large)
    assert format_number_display(1234567, "international") == "1,234,567"
    assert format_number_display(1234567, "german") == "1.234.567"
    assert format_number_display(1234567, "dot_only") == "1234567"
    assert format_number_display(1234567, "comma_only") == "1234567"

    assert format_number_display(-1234567, "international") == "-1,234,567"
    assert format_number_display(-1234567, "german") == "-1.234.567"
    assert format_number_display(-999, "german") == "-999"
    assert format_number_display(0, "german") == "0"

    # Floats (positive, negative, fractional, high precision)
    assert format_number_display(1234.56, "international") == "1,234.56"
    assert format_number_display(1234.56, "german") == "1.234,56"
    assert format_number_display(1234.56, "dot_only") == "1234.56"
    assert format_number_display(1234.56, "comma_only") == "1234,56"

    assert format_number_display(-1234567.89123, "international") == "-1,234,567.89123"
    assert format_number_display(-1234567.89123, "german") == "-1.234.567,89123"
    assert format_number_display(-0.5, "german") == "-0,5"
    assert format_number_display(-0.5, "international") == "-0.5"
    assert format_number_display(42.5, "german") == "42,5"

    # Scientific notation & non-finite floats
    assert format_number_display(1.23e20, "international") == "1.23e+20"
    assert format_number_display(1.23e20, "german") == "1,23e+20"
    assert format_number_display(1.23e20, "comma_only") == "1,23e+20"
    assert format_number_display(1e-5, "german") == "1e-05"
    assert format_number_display(float("inf"), "german") == "inf"
    assert format_number_display(float("nan"), "german") == "nan"

    # Bool must not be formatted as number
    assert format_number_display(True, "german") == "True"  # type: ignore[arg-type]
    assert format_number_display(False, "international") == "False"  # type: ignore[arg-type]


def test_format_number_edit_strips_thousands_and_adapts_decimal() -> None:
    assert format_number_edit(1234567, "international") == "1234567"
    assert format_number_edit(1234567, "german") == "1234567"
    assert format_number_edit(1234.56, "international") == "1234.56"
    assert format_number_edit(1234.56, "dot_only") == "1234.56"
    assert format_number_edit(1234.56, "german") == "1234,56"
    assert format_number_edit(1234.56, "comma_only") == "1234,56"
    assert format_number_edit(-0.25, "german") == "-0,25"


# ---------------------------------------------------------------------------
# 2. VirtualCsvTableModel Display Formatting, Text Protection & Live Update
# ---------------------------------------------------------------------------


def test_table_model_number_format_live_switch_and_text_protection(
    qtbot: Any, tmp_path: Path
) -> None:
    csv_path = tmp_path / "nums.csv"
    csv_path.write_text(
        "code;qty;price;raw_text_num\n"
        "000123;1234567;1234.56;1234.56\n"
        "000456;-2500;-0.75;9876,50\n",
        encoding="utf-8",
    )

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(
            CsvImportConfig(
                path=csv_path,
                delimiter=";",
                all_as_text=False,
                column_types={0: "text", 1: "integer", 2: "float", 3: "text"},
            )
        )
        model = VirtualCsvTableModel(engine, debounce_ms=0)
        model.set_snapshot(snap)
        _wait_page0(qtbot, model)

        changed_signals: list[tuple[int, int]] = []
        model.dataChanged.connect(
            lambda tl, br, _roles: changed_signals.append((tl.row(), br.row()))
        )

        # Default: dot_only
        assert model.number_display_format == "dot_only"
        assert model.data(model.index(0, 0), Qt.ItemDataRole.DisplayRole) == "000123"
        assert model.data(model.index(0, 1), Qt.ItemDataRole.DisplayRole) == "1234567"
        assert model.data(model.index(0, 2), Qt.ItemDataRole.DisplayRole) == "1234.56"
        assert model.data(model.index(0, 3), Qt.ItemDataRole.DisplayRole) == "1234.56"

        # Switch to German -> immediate live update without clearing PageCache
        changed_signals.clear()
        model.set_number_display_format("german")
        assert len(changed_signals) == 1
        assert 0 in model.cached_page_indices
        assert model.data(model.index(0, 0), Qt.ItemDataRole.DisplayRole) == "000123"
        assert model.data(model.index(0, 1), Qt.ItemDataRole.DisplayRole) == "1.234.567"
        assert model.data(model.index(1, 1), Qt.ItemDataRole.DisplayRole) == "-2.500"
        assert model.data(model.index(0, 2), Qt.ItemDataRole.DisplayRole) == "1.234,56"
        assert model.data(model.index(1, 2), Qt.ItemDataRole.DisplayRole) == "-0,75"
        # Text column remains untouched
        assert model.data(model.index(0, 3), Qt.ItemDataRole.DisplayRole) == "1234.56"
        assert model.data(model.index(1, 3), Qt.ItemDataRole.DisplayRole) == "9876,50"
        # EditRole omits thousands separators and adapts decimal comma
        assert model.data(model.index(0, 1), Qt.ItemDataRole.EditRole) == "1234567"
        assert model.data(model.index(0, 2), Qt.ItemDataRole.EditRole) == "1234,56"

        # Switch to International
        model.set_number_display_format("international")
        assert model.data(model.index(0, 1), Qt.ItemDataRole.DisplayRole) == "1,234,567"
        assert model.data(model.index(0, 2), Qt.ItemDataRole.DisplayRole) == "1,234.56"
        assert model.data(model.index(0, 2), Qt.ItemDataRole.EditRole) == "1234.56"
        assert model.data(model.index(0, 0), Qt.ItemDataRole.DisplayRole) == "000123"

        # Switch to Comma-Only
        model.set_number_display_format("comma_only")
        assert model.data(model.index(0, 1), Qt.ItemDataRole.DisplayRole) == "1234567"
        assert model.data(model.index(0, 2), Qt.ItemDataRole.DisplayRole) == "1234,56"
        assert model.data(model.index(0, 3), Qt.ItemDataRole.DisplayRole) == "1234.56"

        # Underlying engine values were NEVER mutated by display formatting
        raw_page = engine.fetch_page(0, 2)
        assert raw_page[snap.columns[1].col_id] == [1234567, -2500]
        assert raw_page[snap.columns[2].col_id] == [1234.56, -0.75]

        # Editing a numeric cell with German comma updates cache with coerced float & formats it
        model.set_number_display_format("german")
        assert model.setData(model.index(0, 2), "9876,54", Qt.ItemDataRole.EditRole) is True
        assert model.data(model.index(0, 2), Qt.ItemDataRole.DisplayRole) == "9.876,54"
        assert model.data(model.index(0, 2), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_RIGHT

        QThreadPool.globalInstance().waitForDone(2000)


# ---------------------------------------------------------------------------
# 3. Calc Cell Alignment (Text Left / Int, Float, Date Right) & Frozen View
# ---------------------------------------------------------------------------


def test_calc_alignment_import_gang1_and_gang2_and_conversions(
    qtbot: Any, tmp_path: Path
) -> None:
    csv_path = tmp_path / "align.csv"
    csv_path.write_text(
        "name;qty;price;datum;plz\n"
        "Alpha;100;12.5;31.12.2025;01234\n"
        "Beta;200;45.0;offen;09876\n",
        encoding="utf-8",
    )

    # Test both Gang-2 ("eco") and Gang-1 ("turbo") date flag propagation on import
    for mem_mode in ("eco", "turbo"):
        with CsvEngine(temp_root=tmp_path / f"temp_{mem_mode}", memory_mode=mem_mode) as engine:
            snap = engine.load_csv(
                CsvImportConfig(
                    path=csv_path,
                    delimiter=";",
                    all_as_text=False,
                    column_types={
                        0: "text",
                        1: "integer",
                        2: "float",
                        3: "date_dmy",
                        4: "text",
                    },
                    import_date_target_format="TT.MM.JJJJ",
                )
            )
            assert snap.columns[0].is_date is False
            assert snap.columns[1].is_date is False
            assert snap.columns[2].is_date is False
            assert snap.columns[3].is_date is True
            assert snap.columns[4].is_date is False

            model = VirtualCsvTableModel(engine, debounce_ms=0)
            model.set_snapshot(snap)
            _wait_page0(qtbot, model)

            # Text -> Left
            assert model.data(model.index(0, 0), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_LEFT
            assert model.data(model.index(0, 4), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_LEFT
            # Int64 & Float64 -> Right
            assert model.data(model.index(0, 1), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_RIGHT
            assert model.data(model.index(0, 2), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_RIGHT
            # Date column: valid date -> Right; unparsable text ("offen") -> Left
            assert model.data(model.index(0, 3), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_RIGHT
            assert model.data(model.index(1, 3), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_LEFT
            # Phantom cell -> Left
            assert (
                model.data(model.index(0, 5), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_LEFT
            )

            # Free text edited into numeric column -> Left; sibling numeric row stays Right
            assert model.setData(model.index(1, 1), "N/A", Qt.ItemDataRole.EditRole) is True
            assert model.data(model.index(1, 1), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_LEFT
            assert model.data(model.index(0, 1), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_RIGHT

            # Duplicate date column preserves is_date=True
            dup_snap = engine.duplicate_column(snap.columns[3].col_id)
            assert dup_snap.columns[4].is_date is True

            # Convert date column explicitly to Text -> is_date becomes False -> Left aligned
            txt_snap = engine.convert_column_type(
                ColumnTypeConversionConfig(
                    col_ids=[dup_snap.columns[3].col_id],
                    target_type="text",
                    in_place=True,
                )
            )
            assert txt_snap.columns[3].is_date is False
            model.apply_snapshot(txt_snap)
            _wait_page0(qtbot, model)
            assert model.data(model.index(0, 3), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_LEFT

            # Convert text column to Date via DateFormatDialog / engine -> is_date=True -> Right
            dt_snap = engine.convert_date_format(
                DateConversionConfig(
                    col_ids=[txt_snap.columns[3].col_id],
                    source_mode="auto_dmy",
                    target_format="JJJJ-MM-TT",
                    in_place=True,
                )
            )
            assert dt_snap.columns[3].is_date is True
            model.apply_snapshot(dt_snap)
            _wait_page0(qtbot, model)
            assert model.data(model.index(0, 3), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_RIGHT
            assert model.data(model.index(1, 3), Qt.ItemDataRole.TextAlignmentRole) == ALIGN_LEFT

            QThreadPool.globalInstance().waitForDone(2000)


def test_frozen_columns_inherit_number_format_and_alignment(
    qtbot: Any, tmp_path: Path
) -> None:
    csv_path = tmp_path / "frozen.csv"
    csv_path.write_text("label;amount;datum\nTest;2500.5;01.05.2026\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        win = MainWindow(engine=engine)
        qtbot.addWidget(win)
        win.show()

        snap = engine.load_csv(
            CsvImportConfig(
                path=csv_path,
                delimiter=";",
                all_as_text=False,
                column_types={0: "text", 1: "float", 2: "date_dmy"},
            )
        )
        win.table_model.set_snapshot(snap)
        _wait_page0(qtbot, win.table_model)

        win.apply_number_display_format("german", persist=False)
        win.table_view.freeze_columns(2)
        fv = win.table_view.frozen_view
        assert fv.model() is win.table_model
        assert fv.model().data(fv.model().index(0, 0), Qt.ItemDataRole.TextAlignmentRole) == (
            ALIGN_LEFT
        )
        assert fv.model().data(fv.model().index(0, 1), Qt.ItemDataRole.TextAlignmentRole) == (
            ALIGN_RIGHT
        )
        assert fv.model().data(fv.model().index(0, 1), Qt.ItemDataRole.DisplayRole) == "2.500,5"

        QThreadPool.globalInstance().waitForDone(2000)


# ---------------------------------------------------------------------------
# 4. MainWindow View -> Zahlenformat Menu & QSettings Persistence
# ---------------------------------------------------------------------------


def test_main_window_view_number_format_menu_and_persistence(
    qtbot: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    import csv_editor.ui.main_window as mw_mod

    ini_path = tmp_path / "csv_editor_settings.ini"
    real_qsettings = QSettings

    def _isolated_settings(*_args: Any, **_kwargs: Any) -> QSettings:
        return real_qsettings(str(ini_path), real_qsettings.Format.IniFormat)

    monkeypatch.setattr(mw_mod, "QSettings", _isolated_settings)

    csv_path = tmp_path / "menu_nums.csv"
    csv_path.write_text("val\n12345.67\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "temp1") as engine1:
        win1 = MainWindow(engine=engine1)
        qtbot.addWidget(win1)
        snap = engine1.load_csv(
            CsvImportConfig(path=csv_path, delimiter=";", all_as_text=False)
        )
        win1.table_model.set_snapshot(snap)
        _wait_page0(qtbot, win1.table_model)

        # Verify View -> Zahlenformat submenu and exclusive QActionGroup
        view_menus = [
            act.menu()
            for act in win1.menuBar().actions()
            if act.menu() is not None and act.text() == "&Ansicht"
        ]
        assert len(view_menus) == 1
        submenus = [
            act.menu() for act in view_menus[0].actions() if act.menu() is not None
        ]
        assert any(m.title() == "Zahlenformat" for m in submenus)

        # Trigger each format via its QAction
        expected_by_fmt: list[tuple[NumberDisplayFormat, Any, str]] = [
            ("international", win1.action_num_fmt_international, "12,345.67"),
            ("german", win1.action_num_fmt_german, "12.345,67"),
            ("dot_only", win1.action_num_fmt_dot_only, "12345.67"),
            ("comma_only", win1.action_num_fmt_comma_only, "12345,67"),
        ]
        for fmt_name, action, expected_str in expected_by_fmt:
            action.trigger()
            assert win1.number_display_format == fmt_name
            assert action.isChecked()
            checked_count = sum(
                1
                for a in (
                    win1.action_num_fmt_international,
                    win1.action_num_fmt_german,
                    win1.action_num_fmt_dot_only,
                    win1.action_num_fmt_comma_only,
                )
                if a.isChecked()
            )
            assert checked_count == 1
            assert (
                win1.table_model.data(
                    win1.table_model.index(0, 0), Qt.ItemDataRole.DisplayRole
                )
                == expected_str
            )
            check_settings = _isolated_settings()
            assert check_settings.value("number_display_format") == fmt_name

        # Leave persisted as "german" and verify restoration on a fresh MainWindow
        win1.action_num_fmt_german.trigger()
        QThreadPool.globalInstance().waitForDone(2000)

    with CsvEngine(temp_root=tmp_path / "temp2") as engine2:
        win2 = MainWindow(engine=engine2)
        qtbot.addWidget(win2)
        assert win2.number_display_format == "german"
        assert win2.action_num_fmt_german.isChecked()
        assert not win2.action_num_fmt_dot_only.isChecked()
        QThreadPool.globalInstance().waitForDone(2000)


# ---------------------------------------------------------------------------
# 5. DateFormatDialog Scrollbar Fix & Single Preview Refresh
# ---------------------------------------------------------------------------


def test_date_format_dialog_scrollbar_no_jump_and_single_preview_refresh(
    qtbot: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    csv_path = tmp_path / "dates_scroll.csv"
    lines = ["datum"] + [f"2025-01-{day:02d}" for day in range(1, 25)]
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=csv_path, delimiter=";"))
        dlg = DateFormatDialog(engine, snap.columns)
        qtbot.addWidget(dlg)
        lw = dlg.preset_list
        lw.setFixedHeight(90)
        dlg.show()
        QApplication.processEvents()

        assert lw.verticalScrollMode() == QAbstractItemView.ScrollMode.ScrollPerPixel
        assert lw.uniformItemSizes() is True
        assert lw.isWrapping() is False
        assert (
            dlg.preview_table.verticalScrollMode()
            == QAbstractItemView.ScrollMode.ScrollPerPixel
        )

        sb = lw.verticalScrollBar()
        assert sb.maximum() > 0

        # 1. Drag slider from top far past bottom and horizontally -> must stay at maximum()
        sb.setValue(0)
        QApplication.processEvents()
        p_start = QPointF(sb.width() / 2.0, 24.0)
        QApplication.sendEvent(
            sb,
            QMouseEvent(
                QMouseEvent.Type.MouseButtonPress,
                p_start,
                sb.mapToGlobal(p_start),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        for pt in (
            QPointF(sb.width() / 2.0, float(sb.height() + 50)),
            QPointF(sb.width() / 2.0, float(sb.height() + 300)),
            QPointF(250.0, float(sb.height() + 300)),
        ):
            QApplication.sendEvent(
                sb,
                QMouseEvent(
                    QMouseEvent.Type.MouseMove,
                    pt,
                    sb.mapToGlobal(pt),
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                ),
            )
            assert sb.value() == sb.maximum()
        QApplication.sendEvent(
            sb,
            QMouseEvent(
                QMouseEvent.Type.MouseButtonRelease,
                pt,
                sb.mapToGlobal(pt),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )

        # 2. Drag slider from bottom far past top and horizontally -> must stay at minimum() (0)
        sb.setValue(sb.maximum())
        QApplication.processEvents()
        p_bot = QPointF(sb.width() / 2.0, max(12.0, float(sb.height() - 28)))
        QApplication.sendEvent(
            sb,
            QMouseEvent(
                QMouseEvent.Type.MouseButtonPress,
                p_bot,
                sb.mapToGlobal(p_bot),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        for pt in (
            QPointF(sb.width() / 2.0, 0.0),
            QPointF(sb.width() / 2.0, -250.0),
            QPointF(-250.0, -250.0),
        ):
            QApplication.sendEvent(
                sb,
                QMouseEvent(
                    QMouseEvent.Type.MouseMove,
                    pt,
                    sb.mapToGlobal(pt),
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                ),
            )
            assert sb.value() == sb.minimum()
        QApplication.sendEvent(
            sb,
            QMouseEvent(
                QMouseEvent.Type.MouseButtonRelease,
                pt,
                sb.mapToGlobal(pt),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )

        # 3. Mouse wheel at top and bottom bounds must never wrap around
        sb.setValue(0)
        QApplication.processEvents()
        wheel_up = QWheelEvent(
            QPointF(40, 40),
            lw.viewport().mapToGlobal(QPointF(40, 40)),
            QPoint(0, 0),
            QPoint(0, 240),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(lw.viewport(), wheel_up)
        assert sb.value() == 0

        sb.setValue(sb.maximum())
        QApplication.processEvents()
        wheel_down = QWheelEvent(
            QPointF(40, 40),
            lw.viewport().mapToGlobal(QPointF(40, 40)),
            QPoint(0, 0),
            QPoint(0, -240),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(lw.viewport(), wheel_down)
        assert sb.value() == sb.maximum()

        # 4. Selecting a preset triggers preview refresh exactly once (no double refresh)
        refresh_calls = 0
        orig_preview = engine.preview_date_conversion

        def _counting_preview(*args: Any, **kwargs: Any) -> list[tuple[Any, Any]]:
            nonlocal refresh_calls
            refresh_calls += 1
            return orig_preview(*args, **kwargs)

        monkeypatch.setattr(engine, "preview_date_conversion", _counting_preview)
        lw.setCurrentRow(2)
        QApplication.processEvents()
        assert refresh_calls == 1
        assert dlg.target_format_edit.text() == "JJJJ-MM-TT"
