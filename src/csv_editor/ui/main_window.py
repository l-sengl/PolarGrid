"""Main application window for the High-Performance CSV Editor."""

from __future__ import annotations

import datetime
import faulthandler
import os
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TextIO

from PySide6.QtCore import QSettings, Qt, QThreadPool, QTimer
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.file_lock import (
    DocumentLockManager,
    FileFingerprint,
    capture_file_fingerprint,
    has_external_modification,
)
from csv_editor.engine.recipe import Recipe, RecipeRunner
from csv_editor.engine.types import (
    CancelToken,
    ConcreteLineTerminator,
    CsvExportConfig,
    CsvImportConfig,
    ExpressionMode,
    FilterCondition,
    LineTerminatorOption,
    MemoryMode,
    NumberDisplayFormat,
    SelectionStats,
    SortSpec,
    TableSnapshot,
)
from csv_editor.ui.dialogs.autofilter import AutoFilterDialog
from csv_editor.ui.dialogs.column_type_dialog import ColumnTypeDialog
from csv_editor.ui.dialogs.date_format_dialog import DateFormatDialog
from csv_editor.ui.dialogs.export_dialog import ExportDialog
from csv_editor.ui.dialogs.find_replace import FindReplaceDialog
from csv_editor.ui.dialogs.import_wizard import ImportWizardDialog
from csv_editor.ui.dialogs.mass_ops import (
    DeduplicateDialog,
    DeleteEveryNthDialog,
    TextTransformDialog,
)
from csv_editor.ui.dialogs.mojibake_repair import MojibakeRepairDialog
from csv_editor.ui.dialogs.python_calc import PythonCalcDialog
from csv_editor.ui.dialogs.recipe_panel import RecipePanelDialog
from csv_editor.ui.dialogs.sort_dialog import SortDialog
from csv_editor.ui.dialogs.text_to_cols import TextToColumnsDialog
from csv_editor.ui.formula_bar import FormulaBar
from csv_editor.ui.table_model import VirtualCsvTableModel
from csv_editor.ui.table_view import ROW_HEIGHT_PX as ROW_HEIGHT_PX
from csv_editor.ui.table_view import SpreadsheetTableView
from csv_editor.ui.workers import ProgressDialog, TaskCallable, TaskWorker

_PSUTIL_PROC: Any | None = None


def get_process_rss_mb() -> float:
    """Return current process resident set size (RSS) in megabytes."""
    global _PSUTIL_PROC
    try:
        if _PSUTIL_PROC is None:
            import psutil  # type: ignore[import-untyped]

            _PSUTIL_PROC = psutil.Process(os.getpid())
        return float(_PSUTIL_PROC.memory_info().rss) / (1024 * 1024)
    except Exception:  # noqa: BLE001
        pass

    # Lightweight Linux fallback without psutil
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            parts = fh.read().split()
            if len(parts) >= 2:
                pages = int(parts[1])
                page_size = os.sysconf("SC_PAGE_SIZE")
                return (pages * page_size) / (1024 * 1024)
    except Exception:  # noqa: BLE001
        pass

    return 0.0


def _render_arrow_pixmap(
    direction: Literal["undo", "redo"],
    color: QColor,
    logical_size: int = 16,
    dpr: float = 1.0,
) -> QPixmap:
    """Render a crisp anti-aliased curved undo/redo arrow pixmap."""
    px_size = max(16, int(round(logical_size * dpr)))
    pm = QPixmap(px_size, px_size)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(color)
    pen.setWidthF(1.8)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    scale = logical_size / 16.0
    if direction == "redo":
        painter.translate(logical_size, 0.0)
        painter.scale(-scale, scale)
    else:
        painter.scale(scale, scale)

    # Curved shaft from bottom-right up and across to top-left
    arc = QPainterPath()
    arc.moveTo(12.2, 12.2)
    arc.cubicTo(13.8, 9.2, 12.4, 5.4, 8.2, 5.4)
    arc.lineTo(3.4, 5.4)
    painter.drawPath(arc)

    # Arrowhead pointing left
    head = QPainterPath()
    head.moveTo(6.4, 2.6)
    head.lineTo(3.0, 5.4)
    head.lineTo(6.4, 8.2)
    painter.drawPath(head)

    painter.end()
    return pm


def _create_history_arrow_icon(
    direction: Literal["undo", "redo"],
    palette: QPalette,
) -> QIcon:
    """Create a theme-aware vector arrow icon with normal and disabled states."""
    icon = QIcon()
    normal_color = palette.color(QPalette.ColorGroup.Active, QPalette.ColorRole.ButtonText)
    disabled_color = palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText)
    for dpr in (1.0, 2.0):
        icon.addPixmap(
            _render_arrow_pixmap(direction, normal_color, 16, dpr),
            QIcon.Mode.Normal,
            QIcon.State.Off,
        )
        icon.addPixmap(
            _render_arrow_pixmap(direction, disabled_color, 16, dpr),
            QIcon.Mode.Disabled,
            QIcon.State.Off,
        )
    return icon


def _detect_concrete_eol(
    path: Path | None,
    line_terminator: LineTerminatorOption = "auto",
) -> ConcreteLineTerminator:
    """Resolve an import line terminator ('auto' or explicit) to a concrete export EOL."""
    if line_terminator in ("\r\n", "\n", "\r"):
        return line_terminator
    if path is not None:
        try:
            with open(path, "rb") as fh:
                sample = fh.read(65_536)
            if b"\r\n" in sample:
                return "\r\n"
            if b"\n" in sample:
                return "\n"
            if b"\r" in sample:
                return "\r"
        except OSError:
            pass
    return "\r\n" if os.name == "nt" else "\n"


class MainWindow(QMainWindow):
    """Primary desktop window hosting menus, toolbar, virtual QTableView, and status bar."""

    def __init__(
        self,
        engine: CsvEngine | None = None,
        parent: QWidget | None = None,
        confirm_unsaved_on_close: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine if engine is not None else CsvEngine()
        self._current_file: Path | None = None
        self._clean_snapshot: TableSnapshot | None = None
        self._active_export_template: CsvExportConfig | None = None
        self._lock_manager = DocumentLockManager()
        self._doc_open_mode: Literal["normal", "read_only", "working_copy"] = "normal"
        self._working_copy_source_name: str | None = None
        self._file_fingerprint: FileFingerprint | None = None
        self._last_lock_heartbeat: float = 0.0
        self._confirm_unsaved_on_close: bool = (
            confirm_unsaved_on_close
            if confirm_unsaved_on_close is not None
            else ("PYTEST_CURRENT_TEST" not in os.environ)
        )
        self._force_closing: bool = False
        self._active_tasks: list[tuple[TaskWorker, ProgressDialog]] = []
        self._find_dialog: FindReplaceDialog | None = None
        self._stats_generation: int = 0
        self._stats_cancel: CancelToken | None = None
        self._stats_workers: set[TaskWorker] = set()

        self.setWindowTitle("CSV Editor (10M+ Zeilen)")
        self.resize(1200, 760)
        self.setAcceptDrops(True)

        self._model = VirtualCsvTableModel(self._engine, parent=self)
        self._model.set_task_runner(self._run_table_task)
        self._model.snapshot_changed.connect(self._on_snapshot_changed)
        self._table_view = SpreadsheetTableView(
            self._engine,
            parent=self,
            task_runner=self._run_table_task,
        )
        self._table_view.setModel(self._model)
        self._table_view.filter_requested.connect(self.open_autofilter_dialog)
        self._table_view.sort_requested.connect(self.toggle_column_sort)
        self._table_view.sort_direction_requested.connect(self.sort_by_column)
        self._table_view.mojibake_requested.connect(self.open_mojibake_dialog)
        self._table_view.column_type_requested.connect(self.open_column_type_dialog)
        self._table_view.date_format_requested.connect(self.open_date_format_dialog)
        self._table_view.current_cell_changed.connect(self._on_current_cell_changed)
        if self._table_view.selectionModel() is not None:
            self._table_view.selectionModel().selectionChanged.connect(
                self._schedule_selection_stats
            )

        self._formula_bar = FormulaBar(self)
        self._formula_bar.commit_requested.connect(self._on_formula_bar_commit)
        self._formula_bar.open_python_dialog_requested.connect(self.open_python_calc_dialog)

        central = QWidget(self)
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(self._formula_bar)
        central_layout.addWidget(self._table_view, 1)
        self.setCentralWidget(central)

        self._build_actions_and_menus()
        self._build_status_bar()
        self._init_memory_mode_from_settings()
        self._init_number_display_format_from_settings()
        self._update_ui_state()

        self._stats_timer = QTimer(self)
        self._stats_timer.setSingleShot(True)
        self._stats_timer.setInterval(100)
        self._stats_timer.timeout.connect(self._dispatch_selection_stats)

        self._ram_timer = QTimer(self)
        self._ram_timer.setInterval(4000)
        self._ram_timer.timeout.connect(self._update_ram_label)
        self._ram_timer.start()
        self._update_ram_label()

    @property
    def engine(self) -> CsvEngine:
        return self._engine

    @property
    def table_model(self) -> VirtualCsvTableModel:
        return self._model

    @property
    def table_view(self) -> SpreadsheetTableView:
        return self._table_view

    @property
    def formula_bar(self) -> FormulaBar:
        return self._formula_bar

    @property
    def is_dirty(self) -> bool:
        """Return True if the active document has unsaved modifications."""
        snap = self._model.snapshot
        if snap is None or self._clean_snapshot is None:
            return False
        return snap is not self._clean_snapshot

    def mark_clean(self) -> None:
        """Mark the currently displayed snapshot as clean (saved)."""
        self._clean_snapshot = self._model.snapshot
        self._update_ui_state()

    def _on_snapshot_changed(self, snapshot: object) -> None:
        if snapshot is None:
            self._clean_snapshot = None
        elif self._clean_snapshot is None and isinstance(snapshot, TableSnapshot):
            self._clean_snapshot = snapshot
        self._update_ui_state()
        if self._find_dialog is not None and self._model.snapshot is not None:
            self._find_dialog.set_columns(self._model.snapshot.columns)
        self._schedule_selection_stats()

    def _run_table_task(
        self,
        title: str,
        initial_message: str,
        fn: TaskCallable,
        on_finished: Callable[[Any], None],
    ) -> None:
        self._run_background_task(
            title=title,
            initial_message=initial_message,
            fn=fn,
            on_finished=on_finished,
        )

    def _build_actions_and_menus(self) -> None:
        # Actions
        self.action_open = QAction("Öffnen...", self)
        self.action_open.setShortcut(QKeySequence.StandardKey.Open)
        self.action_open.triggered.connect(self.open_file_dialog)

        self.action_save = QAction("Speichern", self)
        self.action_save.setShortcut(QKeySequence.StandardKey.Save)
        self.action_save.triggered.connect(lambda: self.save_current_file())

        self.action_export = QAction("Speichern unter", self)
        self.action_export.setShortcut(QKeySequence("Ctrl+Shift+S"))
        self.action_export.setToolTip("Speichern unter / Exportieren (Strg+Umschalt+S)")
        self.action_export.triggered.connect(lambda: self.export_file_dialog())

        self.action_run_template = QAction("Vorlage ausführen...", self)
        self.action_run_template.triggered.connect(self.run_template_file_dialog)

        self.action_exit = QAction("Beenden", self)
        self.action_exit.setShortcut(QKeySequence.StandardKey.Quit)
        self.action_exit.triggered.connect(self.close)

        self.action_undo = QAction("Rückgängig", self)
        self.action_undo.setIcon(_create_history_arrow_icon("undo", self.palette()))
        self.action_undo.setIconText("↩")
        self.action_undo.setToolTip("Rückgängig (Strg+Z)")
        self.action_undo.setShortcut(QKeySequence.StandardKey.Undo)
        self.action_undo.triggered.connect(self.perform_undo)

        self.action_redo = QAction("Wiederholen", self)
        self.action_redo.setIcon(_create_history_arrow_icon("redo", self.palette()))
        self.action_redo.setIconText("↪")
        self.action_redo.setToolTip("Wiederholen (Strg+Y)")
        self.action_redo.setShortcut(QKeySequence.StandardKey.Redo)
        self.action_redo.triggered.connect(self.perform_redo)

        self.action_copy = QAction("Kopieren", self)
        self.action_copy.triggered.connect(self._table_view.copy_selection)

        self.action_cut = QAction("Ausschneiden", self)
        self.action_cut.triggered.connect(self._table_view.cut_selection)

        self.action_paste = QAction("Einfügen", self)
        self.action_paste.triggered.connect(self._table_view.paste_from_clipboard)

        self.action_clear = QAction("Auswahl leeren", self)
        self.action_clear.triggered.connect(self._table_view.clear_selection)

        self.action_insert_rows = QAction("Zeile(n) einfügen (Strg++)", self)
        self.action_insert_rows.triggered.connect(self._table_view.insert_rows_above_selection)

        self.action_delete_rows = QAction("Ausgewählte Zeilen löschen (Strg+-)", self)
        self.action_delete_rows.triggered.connect(self._table_view.delete_selected_rows)

        self.action_fill_down = QAction("Nach unten ausfüllen (Strg+D)", self)
        self.action_fill_down.triggered.connect(self._table_view.fill_down_selection)

        self.action_fill_right = QAction("Nach rechts ausfüllen (Strg+R)", self)
        self.action_fill_right.triggered.connect(self._table_view.fill_right_selection)

        self.action_goto = QAction("Gehe zu Zeile / Zelle...", self)
        self.action_goto.setShortcut(QKeySequence("Ctrl+G"))
        self.action_goto.triggered.connect(self.open_goto_dialog)

        self.action_find = QAction("Suchen...", self)
        self.action_find.setShortcut(QKeySequence.StandardKey.Find)
        self.action_find.triggered.connect(self.open_find_dialog)

        self.action_replace = QAction("Ersetzen...", self)
        self.action_replace.setShortcut(QKeySequence("Ctrl+H"))
        self.action_replace.triggered.connect(self.open_replace_dialog)

        self.action_sort = QAction("Sortieren...", self)
        self.action_sort.triggered.connect(self.open_sort_dialog)

        self.action_reset_filters = QAction("Alle Filter zurücksetzen", self)
        self.action_reset_filters.triggered.connect(self.reset_all_filters)

        self.action_delete_visible_filtered = QAction(
            "Aktuell sichtbare (gefilterte) Zeilen löschen", self
        )
        self.action_delete_visible_filtered.setIconText("Angezeigte Reihen löschen")
        self.action_delete_visible_filtered.setToolTip(
            "Löscht alle aktuell unter dem aktiven Filter angezeigten Zeilen "
            "(rückgängig machbar mit Strg+Z)"
        )
        self.action_delete_visible_filtered.triggered.connect(
            lambda: self.delete_filtered_rows_action(keep_instead_of_delete=False)
        )

        self.action_keep_only_filtered = QAction(
            "Nicht sichtbare Zeilen löschen (nur gefilterte behalten)", self
        )
        self.action_keep_only_filtered.setIconText("Versteckte Reihen löschen")
        self.action_keep_only_filtered.setToolTip(
            "Löscht alle durch den aktuellen Filter ausgeblendeten Zeilen und behält "
            "nur die angezeigten Zeilen (rückgängig machbar mit Strg+Z)"
        )
        self.action_keep_only_filtered.triggered.connect(
            lambda: self.delete_filtered_rows_action(keep_instead_of_delete=True)
        )

        self.action_delete_every_nth = QAction("Jede n-te Zeile löschen...", self)
        self.action_delete_every_nth.triggered.connect(self.open_delete_every_nth_dialog)

        self.action_deduplicate = QAction("Duplikate entfernen...", self)
        self.action_deduplicate.triggered.connect(self.open_deduplicate_dialog)

        self.action_transform_text = QAction("Text bereinigen / umwandeln...", self)
        self.action_transform_text.triggered.connect(self.open_text_transform_dialog)

        self.action_text_to_cols = QAction("Text in Spalten...", self)
        self.action_text_to_cols.triggered.connect(self.open_text_to_columns_dialog)

        self.action_mojibake_repair = QAction("Encoding / Mojibake reparieren...", self)
        self.action_mojibake_repair.triggered.connect(lambda: self.open_mojibake_dialog(None))

        self.action_column_type = QAction("Spaltentyp ändern (Text / Zahl)...", self)
        self.action_column_type.triggered.connect(lambda: self.open_column_type_dialog(None))

        self.action_date_format = QAction("Datumsformat umstellen...", self)
        self.action_date_format.setShortcut(QKeySequence("Ctrl+1"))
        self.action_date_format.triggered.connect(lambda: self.open_date_format_dialog(None))

        self.action_python_calc = QAction("Berechnete Spalten", self)
        self.action_python_calc.setShortcut(QKeySequence("Ctrl+E"))
        self.action_python_calc.setToolTip(
            "Berechnete Spalten & Python-/Polars-Transformation (Strg+E)"
        )
        self.action_python_calc.triggered.connect(self.open_python_calc_dialog)

        self.action_recipe_panel = QAction("Rezept && Automatisierung...", self)
        self.action_recipe_panel.triggered.connect(lambda: self.open_recipe_panel(None))

        # Menu bar
        menu_bar = self.menuBar()
        file_menu = menu_bar.addMenu("&Datei")
        file_menu.addAction(self.action_open)
        file_menu.addAction(self.action_save)
        file_menu.addAction(self.action_export)
        file_menu.addSeparator()
        file_menu.addAction(self.action_run_template)
        file_menu.addSeparator()
        file_menu.addAction(self.action_exit)

        edit_menu = menu_bar.addMenu("&Bearbeiten")
        edit_menu.addAction(self.action_undo)
        edit_menu.addAction(self.action_redo)
        edit_menu.addSeparator()
        edit_menu.addAction(self.action_copy)
        edit_menu.addAction(self.action_cut)
        edit_menu.addAction(self.action_paste)
        edit_menu.addAction(self.action_clear)
        edit_menu.addSeparator()
        edit_menu.addAction(self.action_insert_rows)
        edit_menu.addAction(self.action_delete_rows)
        edit_menu.addAction(self.action_fill_down)
        edit_menu.addAction(self.action_fill_right)
        edit_menu.addSeparator()
        edit_menu.addAction(self.action_goto)
        edit_menu.addAction(self.action_find)
        edit_menu.addAction(self.action_replace)

        data_menu = menu_bar.addMenu("&Daten")
        data_menu.addAction(self.action_sort)
        data_menu.addAction(self.action_reset_filters)
        data_menu.addSeparator()
        data_menu.addAction(self.action_delete_visible_filtered)
        data_menu.addAction(self.action_keep_only_filtered)
        data_menu.addAction(self.action_delete_every_nth)
        data_menu.addSeparator()
        data_menu.addAction(self.action_deduplicate)
        data_menu.addAction(self.action_transform_text)
        data_menu.addAction(self.action_text_to_cols)
        data_menu.addAction(self.action_mojibake_repair)
        data_menu.addAction(self.action_column_type)
        data_menu.addAction(self.action_date_format)
        data_menu.addSeparator()
        data_menu.addAction(self.action_python_calc)
        data_menu.addAction(self.action_recipe_panel)

        view_menu = menu_bar.addMenu("&Ansicht")
        mem_menu = view_menu.addMenu("Speichermodus")
        mem_group = QActionGroup(self)
        mem_group.setExclusive(True)

        self.action_mem_auto = QAction("Automatisch (empfohlen)", self)
        self.action_mem_auto.setCheckable(True)
        self.action_mem_auto.triggered.connect(lambda: self.apply_memory_mode("auto"))

        self.action_mem_eco = QAction("Sparsam — 8 GB Laptop (< 500 MB)", self)
        self.action_mem_eco.setCheckable(True)
        self.action_mem_eco.triggered.connect(lambda: self.apply_memory_mode("eco"))

        self.action_mem_turbo = QAction("Turbo — Workstation / AWS...", self)
        self.action_mem_turbo.setCheckable(True)
        self.action_mem_turbo.triggered.connect(self.configure_turbo_memory_mode)

        for act in (self.action_mem_auto, self.action_mem_eco, self.action_mem_turbo):
            mem_group.addAction(act)
            mem_menu.addAction(act)

        num_fmt_menu = view_menu.addMenu("Zahlenformat")
        num_fmt_group = QActionGroup(self)
        num_fmt_group.setExclusive(True)

        self.action_num_fmt_international = QAction("International (1,234.56)", self)
        self.action_num_fmt_international.setCheckable(True)
        self.action_num_fmt_international.triggered.connect(
            lambda: self.apply_number_display_format("international")
        )

        self.action_num_fmt_german = QAction("Deutsch (1.234,56)", self)
        self.action_num_fmt_german.setCheckable(True)
        self.action_num_fmt_german.triggered.connect(
            lambda: self.apply_number_display_format("german")
        )

        self.action_num_fmt_dot_only = QAction("Nur Dezimalpunkt (1234.56)", self)
        self.action_num_fmt_dot_only.setCheckable(True)
        self.action_num_fmt_dot_only.triggered.connect(
            lambda: self.apply_number_display_format("dot_only")
        )

        self.action_num_fmt_comma_only = QAction("Nur Dezimalkomma (1234,56)", self)
        self.action_num_fmt_comma_only.setCheckable(True)
        self.action_num_fmt_comma_only.triggered.connect(
            lambda: self.apply_number_display_format("comma_only")
        )

        for act in (
            self.action_num_fmt_international,
            self.action_num_fmt_german,
            self.action_num_fmt_dot_only,
            self.action_num_fmt_comma_only,
        ):
            num_fmt_group.addAction(act)
            num_fmt_menu.addAction(act)

        # Toolbars (two permanently expanded rows so no buttons hide behind overflow '>>')
        self.main_toolbar = QToolBar("Hauptwerkzeugleiste", self)
        self.main_toolbar.setMovable(False)
        self.main_toolbar.setFloatable(False)
        self.main_toolbar.addAction(self.action_open)
        self.main_toolbar.addAction(self.action_save)
        self.main_toolbar.addAction(self.action_export)
        self.main_toolbar.addSeparator()
        self.main_toolbar.addAction(self.action_undo)
        self.main_toolbar.addAction(self.action_redo)
        for hist_action in (self.action_undo, self.action_redo):
            btn = self.main_toolbar.widgetForAction(hist_action)
            if isinstance(btn, QToolButton):
                btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.main_toolbar.addSeparator()
        self.main_toolbar.addAction(self.action_sort)
        self.main_toolbar.addAction(self.action_reset_filters)
        self.main_toolbar.addAction(self.action_delete_visible_filtered)
        self.main_toolbar.addAction(self.action_keep_only_filtered)
        self.main_toolbar.addAction(self.action_find)
        self.addToolBar(self.main_toolbar)

        self.addToolBarBreak()

        self.data_toolbar = QToolBar("Datenwerkzeugleiste", self)
        self.data_toolbar.setMovable(False)
        self.data_toolbar.setFloatable(False)
        self.data_toolbar.addAction(self.action_deduplicate)
        self.data_toolbar.addAction(self.action_text_to_cols)
        self.data_toolbar.addAction(self.action_python_calc)
        self.data_toolbar.addAction(self.action_recipe_panel)
        self.addToolBar(self.data_toolbar)

    def _build_status_bar(self) -> None:
        sb = self.statusBar()
        self.row_count_label = QLabel("Keine Datei geladen", self)
        self.reset_filters_button = QPushButton("Alle Filter zurücksetzen", self)
        self.reset_filters_button.clicked.connect(self.reset_all_filters)
        self.reset_filters_button.setVisible(False)
        self.selection_stats_label = QLabel("", self)
        self.ram_label = QLabel("RAM: -- MB", self)
        sb.addWidget(self.row_count_label)
        sb.addWidget(self.reset_filters_button)
        sb.addPermanentWidget(self.selection_stats_label, 1)
        sb.addPermanentWidget(self.ram_label)

    def _init_memory_mode_from_settings(self) -> None:
        settings = QSettings("CsvEditor", "CsvEditor")
        saved_mode = str(settings.value("memory_mode", "auto"))
        if saved_mode not in ("eco", "auto", "turbo"):
            saved_mode = "auto"
        raw_mb = settings.value("memory_custom_budget_mb", None)
        custom_mb = int(raw_mb) if raw_mb is not None and str(raw_mb).isdigit() else None
        self.apply_memory_mode(saved_mode, custom_budget_mb=custom_mb, persist=False)

    def configure_turbo_memory_mode(self) -> None:
        cur = self._engine.get_memory_status()
        default_mb = max(512, int(cur.cache_budget_bytes // (1024 * 1024)))
        budget_mb, ok = QInputDialog.getInt(
            self,
            "Turbo-Speichermodus (Workstation / AWS)",
            "Cache-Budget in MB (z. B. 4096 für 16 GB RAM, 12288 für 32 GB RAM):",
            default_mb,
            256,
            65_536,
            256,
        )
        if not ok:
            # Restore previous radio check state
            self._sync_memory_mode_actions(cur.mode)
            return
        self.apply_memory_mode("turbo", custom_budget_mb=budget_mb, persist=True)

    def _sync_memory_mode_actions(self, mode: MemoryMode) -> None:
        self.action_mem_auto.setChecked(mode == "auto")
        self.action_mem_eco.setChecked(mode == "eco")
        self.action_mem_turbo.setChecked(mode == "turbo")

    def apply_memory_mode(
        self,
        mode: MemoryMode,
        custom_budget_mb: int | None = None,
        persist: bool = True,
    ) -> None:
        status = self._engine.set_memory_mode(mode, custom_budget_mb=custom_budget_mb)
        self._sync_memory_mode_actions(status.mode)
        # Dynamically scale PageCache (64 pages when >= 2 GB budget, else 8 pages)
        page_cap = 64 if (status.mode != "eco" and status.cache_budget_bytes >= 2 * 1024**3) else 8
        self._model.set_max_cached_pages(page_cap)
        if persist:
            settings = QSettings("CsvEditor", "CsvEditor")
            settings.setValue("memory_mode", status.mode)
            if custom_budget_mb is not None:
                settings.setValue("memory_custom_budget_mb", custom_budget_mb)
            else:
                settings.remove("memory_custom_budget_mb")
        self._update_ram_label(force=True)

    @property
    def number_display_format(self) -> NumberDisplayFormat:
        """Return the active global numeric display format."""
        return self._model.number_display_format

    def _init_number_display_format_from_settings(self) -> None:
        settings = QSettings("CsvEditor", "CsvEditor")
        saved_fmt = str(settings.value("number_display_format", "dot_only"))
        if saved_fmt not in ("international", "german", "dot_only", "comma_only"):
            saved_fmt = "dot_only"
        self.apply_number_display_format(saved_fmt, persist=False)

    def _sync_number_display_format_actions(self, fmt: NumberDisplayFormat) -> None:
        self.action_num_fmt_international.setChecked(fmt == "international")
        self.action_num_fmt_german.setChecked(fmt == "german")
        self.action_num_fmt_dot_only.setChecked(fmt == "dot_only")
        self.action_num_fmt_comma_only.setChecked(fmt == "comma_only")

    def apply_number_display_format(
        self,
        fmt: NumberDisplayFormat,
        persist: bool = True,
    ) -> None:
        """Apply global numeric display formatting immediately and persist in QSettings."""
        self._model.set_number_display_format(fmt)
        self._sync_number_display_format_actions(fmt)
        if persist:
            settings = QSettings("CsvEditor", "CsvEditor")
            settings.setValue("number_display_format", fmt)

    def _update_ram_label(self, force: bool = False) -> None:
        if self._lock_manager.is_holding_lock and (
            time.monotonic() - self._last_lock_heartbeat >= 60.0
        ):
            self._lock_manager.refresh_heartbeat()
            self._last_lock_heartbeat = time.monotonic()
        if not force and (not self.isVisible() or self.isMinimized() or not self.isActiveWindow()):
            return
        st = self._engine.get_memory_status()
        rss_mb = st.rss_bytes / (1024 * 1024) if st.rss_bytes > 0 else get_process_rss_mb()
        used_mb = st.cache_used_bytes / (1024 * 1024)
        budget_mb = st.cache_budget_bytes / (1024 * 1024)
        mode_tag = {"eco": "Eco", "auto": "Auto", "turbo": "Turbo"}[st.mode]
        self.ram_label.setText(
            f"RAM: {rss_mb:,.0f} MB | Cache: {used_mb:,.0f} / {budget_mb:,.0f} MB [{mode_tag}]"
        )

    def _update_ui_state(self) -> None:
        snap = self._model.snapshot
        has_doc = snap is not None
        has_filters = snap is not None and bool(snap.active_filters)
        can_delete_filtered = has_filters and not self.is_read_only
        can_undo = self._engine.can_undo()
        can_redo = self._engine.can_redo()

        self.action_save.setEnabled(has_doc)
        self.action_export.setEnabled(has_doc)
        self.action_undo.setEnabled(can_undo)
        self.action_redo.setEnabled(can_redo)
        undo_desc = self._engine.undo_description if can_undo else None
        redo_desc = self._engine.redo_description if can_redo else None
        self.action_undo.setToolTip(
            f"Rückgängig: {undo_desc} (Strg+Z)" if undo_desc else "Rückgängig (Strg+Z)"
        )
        self.action_redo.setToolTip(
            f"Wiederholen: {redo_desc} (Strg+Y)" if redo_desc else "Wiederholen (Strg+Y)"
        )
        self.action_find.setEnabled(has_doc)
        self.action_replace.setEnabled(has_doc)
        self.action_sort.setEnabled(has_doc)
        self.action_reset_filters.setEnabled(has_filters)
        self.action_delete_visible_filtered.setEnabled(can_delete_filtered)
        self.action_keep_only_filtered.setEnabled(can_delete_filtered)
        self.action_delete_every_nth.setEnabled(has_doc)
        self.action_deduplicate.setEnabled(has_doc)
        self.action_transform_text.setEnabled(has_doc)
        self.action_text_to_cols.setEnabled(has_doc)
        self.action_mojibake_repair.setEnabled(has_doc)
        self.action_column_type.setEnabled(has_doc)
        self.action_date_format.setEnabled(has_doc)
        self.action_python_calc.setEnabled(has_doc)
        self._formula_bar.setEnabled(has_doc)
        self.reset_filters_button.setVisible(has_filters)

        if snap is None:
            self.row_count_label.setText("Keine Datei geladen")
            self.selection_stats_label.setText("")
            self.setWindowTitle("CSV Editor (10M+ Zeilen)")
        else:
            if self._doc_open_mode == "working_copy":
                src_name = self._working_copy_source_name or "Unbenannt"
                file_part = f"Arbeitskopie ({src_name})"
            else:
                file_part = self._current_file.name if self._current_file else "Unbenannt"
                if self._doc_open_mode == "read_only":
                    file_part = f"{file_part} [Schreibgeschützt]"
            dirty_prefix = "*" if self.is_dirty else ""
            self.setWindowTitle(f"{dirty_prefix}{file_part} — CSV Editor")
            if has_filters:
                self.row_count_label.setText(
                    f"Zeilen: {snap.visible_rows:,} von {snap.total_rows:,} (gefiltert) "
                    f"| Spalten: {len(snap.columns)}"
                )
            else:
                self.row_count_label.setText(
                    f"Zeilen: {snap.total_rows:,} | Spalten: {len(snap.columns)}"
                )

    def _run_background_task(
        self,
        title: str,
        initial_message: str,
        fn: TaskCallable,
        on_finished: Callable[[Any], None],
        on_cancelled: Callable[[], None] | None = None,
        on_failed: Callable[[str], None] | None = None,
        modal: bool = True,
    ) -> None:
        cancel_token = CancelToken()
        worker = TaskWorker(fn, cancel_token=cancel_token)
        dialog = ProgressDialog(
            title=title,
            initial_message=initial_message,
            cancel_token=cancel_token,
            parent=self,
            modal=modal,
        )
        task_entry = (worker, dialog)
        self._active_tasks.append(task_entry)

        def _cleanup() -> None:
            dialog.mark_finished()
            if task_entry in self._active_tasks:
                self._active_tasks.remove(task_entry)
            dialog.deleteLater()

        def _handle_finished(result: Any) -> None:
            _cleanup()
            on_finished(result)

        def _handle_cancelled() -> None:
            _cleanup()
            self.statusBar().showMessage("Operation abgebrochen.", 4000)
            if on_cancelled is not None:
                on_cancelled()

        def _handle_failed(error_msg: str) -> None:
            _cleanup()
            if on_failed is not None:
                on_failed(error_msg)
            QMessageBox.critical(self, "Fehler", f"Operation fehlgeschlagen:\n{error_msg}")

        worker.signals.progress.connect(
            dialog.update_progress, Qt.ConnectionType.QueuedConnection
        )
        worker.signals.finished.connect(_handle_finished, Qt.ConnectionType.QueuedConnection)
        worker.signals.cancelled.connect(_handle_cancelled, Qt.ConnectionType.QueuedConnection)
        worker.signals.failed.connect(_handle_failed, Qt.ConnectionType.QueuedConnection)

        dialog.show()
        QThreadPool.globalInstance().start(worker)

    def open_file_dialog(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self,
            "CSV-Datei öffnen",
            str(self._current_file.parent) if self._current_file else str(Path.home()),
            "CSV-Dateien (*.csv *.tsv *.txt);;Alle Dateien (*)",
        )
        if filename:
            self.open_csv_with_wizard(Path(filename))

    def _confirm_discard_before_open(self, next_path: Path) -> bool:
        """Ask before discarding unsaved edits when opening a different CSV file."""
        if not self._confirm_unsaved_on_close or not self.is_dirty:
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Ungespeicherte Änderungen")
        box.setText(
            "Das aktuelle Dokument enthält ungespeicherte Änderungen.\n"
            "Möchten Sie vor dem Öffnen der neuen Datei speichern?"
        )
        btn_save = box.addButton("Speichern", QMessageBox.ButtonRole.AcceptRole)
        btn_discard = box.addButton("Verwerfen", QMessageBox.ButtonRole.DestructiveRole)
        btn_cancel = box.addButton("Abbrechen", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_save)
        box.exec()
        clicked = box.clickedButton()
        if clicked is btn_discard:
            return True
        if clicked is btn_save:
            self.save_current_file(
                on_saved_callback=lambda: self._open_wizard_without_prompt(next_path)
            )
            return False
        _ = btn_cancel
        return False

    def open_csv_with_wizard(self, path: Path) -> None:
        """Show the LibreOffice-inspired ImportWizardDialog and load the CSV asynchronously."""
        if not self._confirm_discard_before_open(path):
            return
        self._open_wizard_without_prompt(path)

    @property
    def is_read_only(self) -> bool:
        """Return True if the current document was opened read-only."""
        return self._doc_open_mode == "read_only"

    @property
    def doc_open_mode(self) -> Literal["normal", "read_only", "working_copy"]:
        """Return the active document open mode ('normal', 'read_only', or 'working_copy')."""
        return self._doc_open_mode

    @property
    def lock_manager(self) -> DocumentLockManager:
        """Return this window's cooperative document lock manager."""
        return self._lock_manager

    def _resolve_lock_for_open(
        self, file_path: Path
    ) -> Literal["normal", "read_only", "working_copy"] | None:
        """Acquire cooperative lockfile or prompt LibreOffice-style conflict resolution."""
        res = self._lock_manager.acquire(file_path)
        if res.acquired:
            self._last_lock_heartbeat = time.monotonic()
            return "normal"
        if res.read_only_dir:
            self.statusBar().showMessage(
                f"Ordner ist schreibgeschützt — '{file_path.name}' wird schreibgeschützt geöffnet.",
                6000,
            )
            return "read_only"

        info = res.conflict
        owner = info.owner_user if info is not None else "unbekannt"
        host = info.hostname if info is not None else "unbekannt"
        pid_part = f", PID {info.pid}" if info is not None and info.pid > 0 else ""
        since_part = ""
        if info is not None and info.acquired_at:
            hhmm = info.acquired_at.split("T")[-1][:5]
            since_part = f", seit {hhmm}"

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Datei bereits geöffnet")
        box.setText(
            f"Die Datei ‚{file_path.name}‘ wird bereits von {owner} auf {host} "
            f"({pid_part.lstrip(', ')}{since_part}) bearbeitet.\n\n"
            "Wie möchten Sie fortfahren?"
        )
        btn_ro = box.addButton("Schreibgeschützt öffnen", QMessageBox.ButtonRole.AcceptRole)
        btn_copy = box.addButton("Arbeitskopie öffnen", QMessageBox.ButtonRole.ActionRole)
        btn_cancel = box.addButton("Abbrechen", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_ro)
        box.exec()
        clicked = box.clickedButton()
        if clicked is btn_ro:
            return "read_only"
        if clicked is btn_copy:
            return "working_copy"
        _ = btn_cancel
        return None

    def _restore_previous_lock_state(
        self,
        prev_file: Path | None,
        prev_mode: Literal["normal", "read_only", "working_copy"],
    ) -> None:
        """Restore the previous document's lockfile if opening a new CSV was cancelled/failed."""
        self._lock_manager.release()
        if prev_file is not None and prev_mode == "normal":
            reacq = self._lock_manager.acquire(prev_file)
            if reacq.acquired:
                self._last_lock_heartbeat = time.monotonic()
            else:
                self._doc_open_mode = "read_only"
        self._model.set_phantom_enabled(self._doc_open_mode != "read_only")
        self._update_ui_state()

    def _open_wizard_without_prompt(self, path: Path) -> None:
        prev_lock = (self._current_file, self._doc_open_mode)
        resolved_mode = self._resolve_lock_for_open(path)
        if resolved_mode is None:
            self._restore_previous_lock_state(*prev_lock)
            return
        wizard = ImportWizardDialog(self._engine, path, parent=self)
        if wizard.exec() != ImportWizardDialog.DialogCode.Accepted:
            self._restore_previous_lock_state(*prev_lock)
            return
        cfg = wizard.get_config()
        self.load_csv_config(cfg, open_mode=resolved_mode, _prev_lock=prev_lock)

    def load_csv_config(
        self,
        cfg: CsvImportConfig,
        open_mode: Literal["normal", "read_only", "working_copy"] | None = None,
        *,
        _prev_lock: (
            tuple[Path | None, Literal["normal", "read_only", "working_copy"]] | None
        ) = None,
    ) -> bool:
        """Stream-import `cfg` on a background thread with progress dialog & cancellation."""
        file_path = Path(cfg.path)
        prev_lock = (
            _prev_lock
            if _prev_lock is not None
            else (self._current_file, self._doc_open_mode)
        )
        if open_mode is None:
            resolved_mode = self._resolve_lock_for_open(file_path)
            if resolved_mode is None:
                self._restore_previous_lock_state(*prev_lock)
                return False
        else:
            resolved_mode = open_mode
            if resolved_mode != "normal":
                self._lock_manager.release()

        concrete_eol = _detect_concrete_eol(file_path, cfg.line_terminator)
        next_export_template = CsvExportConfig(
            path=file_path,
            encoding=cfg.encoding,
            delimiter=cfg.delimiter,
            quote_char=cfg.quote_char or "",
            line_terminator=concrete_eol,
            include_header=cfg.has_header,
        )

        def _on_loaded(snapshot: TableSnapshot) -> None:
            self._doc_open_mode = resolved_mode
            if resolved_mode == "working_copy":
                self._current_file = None
                self._working_copy_source_name = file_path.name
                self._file_fingerprint = None
            else:
                self._current_file = file_path
                self._working_copy_source_name = None
                self._file_fingerprint = capture_file_fingerprint(file_path)
            self._active_export_template = next_export_template
            self._clean_snapshot = snapshot
            self._table_view.show_all_columns()
            self._model.set_phantom_enabled(resolved_mode != "read_only")
            self._model.set_snapshot(snapshot)
            self._update_ui_state()
            mode_hint = (
                " [Schreibgeschützt]"
                if resolved_mode == "read_only"
                else (" [Arbeitskopie]" if resolved_mode == "working_copy" else "")
            )
            self.statusBar().showMessage(
                f"Geladen: {file_path.name}{mode_hint} ({snapshot.total_rows:,} Zeilen)",
                5000,
            )

        self._run_background_task(
            title="CSV importieren",
            initial_message=f"Importiere {file_path.name}...",
            fn=lambda cancel, progress: self._engine.load_csv(
                cfg, cancel=cancel, progress=progress
            ),
            on_finished=_on_loaded,
            on_cancelled=lambda: self._restore_previous_lock_state(*prev_lock),
            on_failed=lambda _err: self._restore_previous_lock_state(*prev_lock),
        )
        return True

    def save_current_file(
        self,
        close_after_save: bool = False,
        on_saved_callback: Callable[[], None] | None = None,
    ) -> bool:
        """Save directly to `_current_file` using the remembered CSV dialect (Ctrl+S)."""
        snap = self._model.snapshot
        if snap is None:
            return False
        if self._current_file is None or self._doc_open_mode in ("read_only", "working_copy"):
            return self.export_file_dialog(
                close_after_save=close_after_save,
                on_saved_callback=on_saved_callback,
            )

        if has_external_modification(self._current_file, self._file_fingerprint):
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Datei extern geändert")
            box.setText(
                f"Die Datei ‚{self._current_file.name}‘ wurde seit dem Öffnen außerhalb "
                "des Editors verändert.\nMöchten Sie sie trotzdem überschreiben?"
            )
            btn_overwrite = box.addButton(
                "Trotzdem überschreiben", QMessageBox.ButtonRole.DestructiveRole
            )
            btn_save_as = box.addButton("Speichern unter...", QMessageBox.ButtonRole.AcceptRole)
            btn_cancel = box.addButton("Abbrechen", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_save_as)
            box.exec()
            clicked = box.clickedButton()
            if clicked is btn_save_as:
                return self.export_file_dialog(
                    close_after_save=close_after_save,
                    on_saved_callback=on_saved_callback,
                )
            if clicked is not btn_overwrite:
                _ = btn_cancel
                return False

        only_visible = False
        if snap.active_filters and snap.visible_rows < snap.total_rows:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Filter aktiv beim Speichern")
            box.setText(
                f"Es sind aktuell nur {snap.visible_rows:,} von {snap.total_rows:,} Zeilen "
                f"sichtbar (Filter aktiv).\nWas soll in '{self._current_file.name}' "
                "gespeichert werden?"
            )
            btn_all = box.addButton("Alle Zeilen speichern", QMessageBox.ButtonRole.AcceptRole)
            btn_vis = box.addButton(
                "Nur gefilterte Zeilen speichern", QMessageBox.ButtonRole.ActionRole
            )
            btn_cancel = box.addButton("Abbrechen", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_all)
            box.exec()
            clicked = box.clickedButton()
            if clicked is btn_cancel or clicked not in (btn_all, btn_vis):
                return False
            only_visible = clicked is btn_vis

        if self._active_export_template is not None:
            tpl = self._active_export_template
            cfg = CsvExportConfig(
                path=self._current_file,
                encoding=tpl.encoding,
                delimiter=tpl.delimiter,
                quote_char=tpl.quote_char,
                line_terminator=tpl.line_terminator,
                include_header=tpl.include_header,
            )
        else:
            cfg = CsvExportConfig(
                path=self._current_file,
                line_terminator=_detect_concrete_eol(self._current_file, "auto"),
            )

        self.export_csv_config(
            cfg,
            only_visible=only_visible,
            close_after_save=close_after_save,
            on_saved_callback=on_saved_callback,
        )
        return True

    def export_file_dialog(
        self,
        close_after_save: bool = False,
        on_saved_callback: Callable[[], None] | None = None,
    ) -> bool:
        snap = self._model.snapshot
        if snap is None:
            return False

        default_path = (
            self._current_file.with_name(f"{self._current_file.stem}_export.csv")
            if self._current_file is not None
            else Path.home() / "export.csv"
        )
        dialog = ExportDialog(
            default_path=default_path,
            has_active_filters=bool(snap.active_filters),
            parent=self,
            initial_config=self._active_export_template,
        )
        if dialog.exec() != ExportDialog.DialogCode.Accepted:
            return False

        cfg = dialog.get_config()
        only_visible = dialog.only_visible()
        self.export_csv_config(
            cfg,
            only_visible=only_visible,
            close_after_save=close_after_save,
            on_saved_callback=on_saved_callback,
        )
        return True

    def export_csv_config(
        self,
        cfg: CsvExportConfig,
        only_visible: bool = False,
        close_after_save: bool = False,
        on_saved_callback: Callable[[], None] | None = None,
    ) -> None:
        """Stream-export the current snapshot asynchronously with progress & cancellation."""
        target_path = Path(cfg.path)
        foreign = self._lock_manager.check_foreign_lock(target_path)
        if foreign is not None:
            pid_part = f", PID {foreign.pid}" if foreign.pid > 0 else ""
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Zieldatei gesperrt")
            box.setText(
                f"Die Datei ‚{target_path.name}‘ wird aktuell von {foreign.owner_user} "
                f"auf {foreign.hostname}{pid_part} bearbeitet.\n\n"
                "Möchten Sie sie trotzdem überschreiben?"
            )
            btn_overwrite = box.addButton(
                "Trotzdem überschreiben", QMessageBox.ButtonRole.DestructiveRole
            )
            btn_cancel = box.addButton("Abbrechen", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_cancel)
            box.exec()
            if box.clickedButton() is not btn_overwrite:
                return

        def _on_exported(_: Any) -> None:
            new_target = Path(cfg.path)
            self._current_file = new_target
            self._working_copy_source_name = None
            self._active_export_template = cfg
            self._file_fingerprint = capture_file_fingerprint(new_target)

            resolved_target = new_target.resolve()
            if self._lock_manager.locked_target_path == resolved_target:
                self._lock_manager.refresh_heartbeat()
                self._last_lock_heartbeat = time.monotonic()
                self._doc_open_mode = "normal"
            else:
                acq = self._lock_manager.acquire(new_target)
                if acq.acquired:
                    self._last_lock_heartbeat = time.monotonic()
                    self._doc_open_mode = "normal"
                else:
                    self._doc_open_mode = "read_only"

            cur_snap = self._model.snapshot
            if not only_visible or (
                cur_snap is not None and cur_snap.visible_rows == cur_snap.total_rows
            ):
                self._clean_snapshot = cur_snap
            self._model.set_phantom_enabled(self._doc_open_mode != "read_only")
            self._update_ui_state()
            self.statusBar().showMessage(
                f"Gespeichert unter {self._current_file.name}", 5000
            )
            if on_saved_callback is not None:
                on_saved_callback()
            if close_after_save:
                self._force_closing = True
                self.close()

        self._run_background_task(
            title="CSV speichern",
            initial_message=f"Speichere nach {Path(cfg.path).name}...",
            fn=lambda cancel, progress: self._engine.export_csv(
                cfg, only_visible=only_visible, cancel=cancel, progress=progress
            ),
            on_finished=_on_exported,
        )

    # ------------------------------------------------------------------
    # Autofilter, Multi-Sort, Find & Replace, Live Selection Stats (Phase 4)
    # ------------------------------------------------------------------

    def _apply_filters_and_sort_async(
        self,
        filters: list[FilterCondition],
        sorts: list[SortSpec],
        title: str = "Filter & Sortierung",
    ) -> None:
        def _on_done(new_snap: TableSnapshot) -> None:
            self._model.apply_snapshot(new_snap)
            self._update_ui_state()

        self._run_background_task(
            title=title,
            initial_message="Berechne Ansicht...",
            fn=lambda cancel, progress: self._engine.apply_filters_and_sort(
                filters, sorts, cancel=cancel, progress=progress
            ),
            on_finished=_on_done,
        )

    def open_autofilter_dialog(self, col_idx: int) -> None:
        snap = self._model.snapshot
        if snap is None or not (0 <= col_idx < len(snap.columns)):
            return
        col = snap.columns[col_idx]

        def _on_values_loaded(result: tuple[list[str], bool]) -> None:
            values, has_more = result
            cur_snap = self._model.snapshot
            if cur_snap is None:
                return
            existing_for_col = [f for f in cur_snap.active_filters if f.col_id == col.col_id]
            dialog = AutoFilterDialog(
                col_id=col.col_id,
                col_name=col.name,
                distinct_values=values,
                has_more=has_more,
                existing_conditions=existing_for_col,
                parent=self,
            )
            if dialog.exec() != AutoFilterDialog.DialogCode.Accepted:
                return

            new_for_col = dialog.build_conditions()
            other_filters = [f for f in cur_snap.active_filters if f.col_id != col.col_id]
            merged_filters = other_filters + new_for_col
            self._apply_filters_and_sort_async(
                merged_filters,
                list(cur_snap.active_sorts),
                title=f"Autofilter: {col.name}",
            )

        self._run_background_task(
            title=f"Autofilter: {col.name}",
            initial_message=f"Lese eindeutige Werte für '{col.name}'...",
            fn=lambda cancel, progress: self._engine.distinct_column_sample(
                col.col_id, limit=1_000, cancel=cancel, progress=progress
            ),
            on_finished=_on_values_loaded,
        )

    def reset_all_filters(self) -> None:
        snap = self._model.snapshot
        if snap is None or not snap.active_filters:
            return
        self._apply_filters_and_sort_async(
            [],
            list(snap.active_sorts),
            title="Filter zurücksetzen",
        )

    def toggle_column_sort(self, col_idx: int) -> None:
        """Cycle single-column direct sort on header click: ASC -> DESC -> unsorted."""
        snap = self._model.snapshot
        if snap is None or not (0 <= col_idx < len(snap.columns)):
            return
        col = snap.columns[col_idx]
        if len(snap.active_sorts) == 1 and snap.active_sorts[0].col_id == col.col_id:
            if not snap.active_sorts[0].descending:
                new_sorts = [SortSpec(col_id=col.col_id, descending=True)]
            else:
                new_sorts = []
        else:
            new_sorts = [SortSpec(col_id=col.col_id, descending=False)]
        self._apply_filters_and_sort_async(
            list(snap.active_filters),
            new_sorts,
            title=f"Sortiere nach {col.name}",
        )

    def sort_by_column(self, col_idx: int, descending: bool) -> None:
        snap = self._model.snapshot
        if snap is None or not (0 <= col_idx < len(snap.columns)):
            return
        col = snap.columns[col_idx]
        self._apply_filters_and_sort_async(
            list(snap.active_filters),
            [SortSpec(col_id=col.col_id, descending=descending)],
            title=f"Sortiere nach {col.name}",
        )

    def open_sort_dialog(self) -> None:
        snap = self._model.snapshot
        if snap is None:
            return
        dialog = SortDialog(
            columns=snap.columns,
            existing_sorts=snap.active_sorts,
            parent=self,
        )
        if dialog.exec() != SortDialog.DialogCode.Accepted:
            return
        new_sorts = dialog.get_sorts()
        self._apply_filters_and_sort_async(
            list(snap.active_filters),
            new_sorts,
            title="Mehrspaltig sortieren",
        )

    def _ensure_find_dialog(self) -> FindReplaceDialog:
        if self._find_dialog is None:
            self._find_dialog = FindReplaceDialog(self)
            self._find_dialog.find_next_requested.connect(self._on_find_next)
            self._find_dialog.replace_all_requested.connect(self._on_replace_all)
        if self._model.snapshot is not None:
            self._find_dialog.set_columns(self._model.snapshot.columns)
        return self._find_dialog

    def open_goto_dialog(self) -> None:
        """Open a quick Go-To Row / Cell dialog (Ctrl+G)."""
        if self._model.snapshot is None or self._model.rowCount() <= 0:
            return
        spec, ok = QInputDialog.getText(
            self,
            "Gehe zu Zeile / Zelle",
            "Zeilennummer (z. B. 500000) oder Zellbezug (z. B. C500):",
        )
        if not ok or not spec.strip():
            return
        if not self._table_view.goto_cell_or_row(spec):
            QMessageBox.information(
                self,
                "Gehe zu Zeile / Zelle",
                f"Ungültige Eingabe: {spec!r}\nBeispiele: 500000, C500, AA10, B",
            )

    def open_find_dialog(self) -> None:
        if self._model.snapshot is None:
            return
        dlg = self._ensure_find_dialog()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        dlg.focus_find()

    def open_replace_dialog(self) -> None:
        if self._model.snapshot is None:
            return
        dlg = self._ensure_find_dialog()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        dlg.focus_replace()

    def _on_find_next(
        self,
        query: str,
        col_ids: object,
        regex: bool,
        case_sensitive: bool,
    ) -> None:
        snap = self._model.snapshot
        if snap is None or snap.visible_rows <= 0 or not snap.columns:
            return
        cur = self._table_view.currentIndex()
        if (
            cur.isValid()
            and 0 <= cur.row() < snap.visible_rows
            and 0 <= cur.column() < len(snap.columns)
        ):
            start_col = cur.column() + 1
            start_row = cur.row()
            if start_col >= len(snap.columns):
                start_col = 0
                start_row = (start_row + 1) % snap.visible_rows
        else:
            start_row, start_col = 0, 0

        col_list = list(col_ids) if isinstance(col_ids, list) else None

        def _apply_hit(hit: tuple[int, str] | None) -> None:
            cur_snap = self._model.snapshot
            if cur_snap is None:
                return
            if hit is None:
                if self._find_dialog is not None:
                    self._find_dialog.set_status("Keine Fundstelle gefunden.")
                return
            hit_row, hit_col_id = hit
            col_idx = next(
                (idx for idx, c in enumerate(cur_snap.columns) if c.col_id == hit_col_id),
                0,
            )
            target_index = self._model.index(hit_row, col_idx)
            self._table_view.setCurrentIndex(target_index)
            self._table_view.scrollTo(target_index)
            if self._find_dialog is not None:
                self._find_dialog.set_status(
                    f"Gefunden in Zeile {hit_row + 1}, Spalte {col_idx + 1}."
                )

        if snap.visible_rows >= 50_000:
            self._run_background_task(
                title="Suchen",
                initial_message=f"Suche nach '{query}'...",
                fn=lambda cancel, _prog: self._engine.find_next(
                    query=query,
                    start_row=start_row,
                    start_col=start_col,
                    col_ids=col_list,
                    regex=regex,
                    case_sensitive=case_sensitive,
                    cancel=cancel,
                ),
                on_finished=_apply_hit,
            )
            return

        try:
            hit = self._engine.find_next(
                query=query,
                start_row=start_row,
                start_col=start_col,
                col_ids=col_list,
                regex=regex,
                case_sensitive=case_sensitive,
            )
        except Exception as exc:  # noqa: BLE001
            if self._find_dialog is not None:
                self._find_dialog.set_status(f"Ungültige Suche: {exc}")
            return

        _apply_hit(hit)

    def _on_replace_all(
        self,
        query: str,
        replacement: str,
        col_ids: object,
        regex: bool,
        case_sensitive: bool,
    ) -> None:
        if self._model.snapshot is None:
            return
        col_list = list(col_ids) if isinstance(col_ids, list) else None

        def _on_done(result: tuple[TableSnapshot, int]) -> None:
            new_snap, count = result
            if count > 0:
                self._model.apply_snapshot(new_snap)
                self._update_ui_state()
            msg = f"{count:,} Vorkommen ersetzt."
            if self._find_dialog is not None:
                self._find_dialog.set_status(msg)
            self.statusBar().showMessage(msg, 5000)

        self._run_background_task(
            title="Alle ersetzen",
            initial_message=f"Ersetze '{query}'...",
            fn=lambda cancel, progress: self._engine.replace_all(
                query=query,
                replacement=replacement,
                col_ids=col_list,
                regex=regex,
                case_sensitive=case_sensitive,
                cancel=cancel,
                progress=progress,
            ),
            on_finished=_on_done,
        )

    def _schedule_selection_stats(self, *_args: Any) -> None:
        if self._model.snapshot is None:
            self.selection_stats_label.setText("")
            return
        self._stats_timer.start()

    def _dispatch_selection_stats(self) -> None:
        if self._model.snapshot is None:
            self.selection_stats_label.setText("")
            return
        row_slices, col_ids = self._table_view.get_selection_slices_and_cols()
        if not row_slices or not col_ids:
            self.selection_stats_label.setText("")
            return

        if self._stats_cancel is not None:
            self._stats_cancel.cancel()

        self._stats_generation += 1
        gen = self._stats_generation
        cancel = CancelToken()
        self._stats_cancel = cancel

        vis_rows = self._model.snapshot.visible_rows
        est_rows = sum(
            max(0, sl.indices(vis_rows)[1] - sl.indices(vis_rows)[0])
            for sl in row_slices
        )
        est_cells = est_rows * len(col_ids)
        if est_cells >= 100_000:
            self.selection_stats_label.setText("Berechne Statistik (0 %)...")

        worker = TaskWorker(
            fn=lambda tok, prog: self._engine.compute_selection_stats(
                row_slices, col_ids, cancel=tok, progress=prog
            ),
            cancel_token=cancel,
        )
        self._stats_workers.add(worker)

        def _cleanup() -> None:
            self._stats_workers.discard(worker)

        def _on_progress(pct: int, msg: str) -> None:
            if gen != self._stats_generation:
                return
            if est_cells >= 100_000:
                self.selection_stats_label.setText(msg or f"Berechne Statistik ({pct} %)...")

        def _on_stats(stats: object) -> None:
            _cleanup()
            if gen != self._stats_generation or not isinstance(stats, SelectionStats):
                return
            self.selection_stats_label.setText(self._format_selection_stats(stats))

        worker.signals.progress.connect(_on_progress, Qt.ConnectionType.QueuedConnection)
        worker.signals.finished.connect(_on_stats, Qt.ConnectionType.QueuedConnection)
        worker.signals.cancelled.connect(_cleanup, Qt.ConnectionType.QueuedConnection)
        worker.signals.failed.connect(lambda _e: _cleanup(), Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(worker)

    @staticmethod
    def _format_number(val: float) -> str:
        if val.is_integer() and abs(val) < 1e15:
            return f"{int(val):,}"
        if abs(val) >= 1e6 or (0 < abs(val) < 1e-4):
            return f"{val:.4g}"
        return f"{val:,.4f}".rstrip("0").rstrip(".")

    @classmethod
    def _format_selection_stats(cls, stats: SelectionStats) -> str:
        if stats.cell_count <= 0:
            return ""
        parts = [f"Anzahl: {stats.non_empty_count:,}"]
        if stats.numeric_count > 0:
            parts.append(f"Numerisch: {stats.numeric_count:,}")
            if stats.sum_val is not None:
                parts.append(f"Summe: {cls._format_number(stats.sum_val)}")
            if stats.avg_val is not None:
                parts.append(f"Mittelwert: {cls._format_number(stats.avg_val)}")
            if stats.min_val is not None:
                parts.append(f"Min: {cls._format_number(stats.min_val)}")
            if stats.max_val is not None:
                parts.append(f"Max: {cls._format_number(stats.max_val)}")
        return " | ".join(parts)

    # ------------------------------------------------------------------
    # Phase 5: Mass Operations (Delete Filtered, N-th, Dedup, Text, Split)
    # ------------------------------------------------------------------

    def delete_filtered_rows_action(self, keep_instead_of_delete: bool = False) -> None:
        snap = self._model.snapshot
        if snap is None or not snap.active_filters or self.is_read_only:
            return
        title = (
            "Nur gefilterte Zeilen behalten"
            if keep_instead_of_delete
            else "Gefilterte Zeilen löschen"
        )

        def _on_done(new_snap: TableSnapshot) -> None:
            removed = snap.total_rows - new_snap.total_rows
            self._model.apply_snapshot(new_snap)
            self._update_ui_state()
            self.statusBar().showMessage(f"{removed:,} Zeile(n) gelöscht.", 5000)

        self._run_background_task(
            title=title,
            initial_message="Aktualisiere Zeilenindex...",
            fn=lambda cancel, progress: self._engine.delete_filtered_rows(
                keep_instead_of_delete=keep_instead_of_delete,
                cancel=cancel,
                progress=progress,
            ),
            on_finished=_on_done,
        )

    def open_delete_every_nth_dialog(self) -> None:
        snap = self._model.snapshot
        if snap is None:
            return
        dlg = DeleteEveryNthDialog(
            total_rows=snap.total_rows,
            visible_rows=snap.visible_rows,
            has_active_filters=bool(snap.active_filters),
            parent=self,
        )
        if dlg.exec() != DeleteEveryNthDialog.DialogCode.Accepted:
            return
        n, offset, on_visible_only = dlg.get_params()

        def _on_done(new_snap: TableSnapshot) -> None:
            removed = snap.total_rows - new_snap.total_rows
            self._model.apply_snapshot(new_snap)
            self._update_ui_state()
            self.statusBar().showMessage(f"{removed:,} Zeile(n) gelöscht.", 5000)

        self._run_background_task(
            title=f"Jede {n}. Zeile löschen",
            initial_message=f"Lösche jede {n}. Zeile...",
            fn=lambda cancel, progress: self._engine.delete_every_nth_row(
                n=n,
                offset=offset,
                on_visible_only=on_visible_only,
                cancel=cancel,
                progress=progress,
            ),
            on_finished=_on_done,
        )

    def open_deduplicate_dialog(self) -> None:
        snap = self._model.snapshot
        if snap is None:
            return
        dlg = DeduplicateDialog(columns=snap.columns, parent=self)
        if dlg.exec() != DeduplicateDialog.DialogCode.Accepted:
            return
        subset_ids, keep = dlg.get_params()
        if not subset_ids:
            return

        def _on_done(result: tuple[TableSnapshot, int]) -> None:
            new_snap, removed = result
            if removed > 0:
                self._model.apply_snapshot(new_snap)
                self._update_ui_state()
            self.statusBar().showMessage(f"{removed:,} Duplikate entfernt.", 5000)

        self._run_background_task(
            title="Duplikate entfernen",
            initial_message="Prüfe auf Duplikate...",
            fn=lambda cancel, progress: self._engine.deduplicate(
                subset_col_ids=subset_ids,
                keep=keep,
                cancel=cancel,
                progress=progress,
            ),
            on_finished=_on_done,
        )

    def open_text_transform_dialog(self) -> None:
        snap = self._model.snapshot
        if snap is None:
            return
        dlg = TextTransformDialog(columns=snap.columns, parent=self)
        if dlg.exec() != TextTransformDialog.DialogCode.Accepted:
            return
        col_ids, mode = dlg.get_params()
        if not col_ids:
            return

        def _on_done(new_snap: TableSnapshot) -> None:
            self._model.apply_snapshot(new_snap)
            self._update_ui_state()
            self.statusBar().showMessage(
                f"Text-Transformation ({mode}) abgeschlossen.", 5000
            )

        self._run_background_task(
            title="Text umwandeln",
            initial_message=f"Wende '{mode}' auf {len(col_ids)} Spalte(n) an...",
            fn=lambda cancel, progress: self._engine.transform_text(
                col_ids=col_ids,
                mode=mode,
                cancel=cancel,
                progress=progress,
            ),
            on_finished=_on_done,
        )

    def open_text_to_columns_dialog(self) -> None:
        snap = self._model.snapshot
        if snap is None or not snap.columns:
            return
        cur = self._table_view.currentIndex()
        initial_col = (
            cur.column() if (cur.isValid() and 0 <= cur.column() < len(snap.columns)) else 0
        )
        dlg = TextToColumnsDialog(
            engine=self._engine,
            columns=snap.columns,
            initial_col_idx=initial_col,
            parent=self,
        )
        if dlg.exec() != TextToColumnsDialog.DialogCode.Accepted:
            return
        col_id, delimiter, max_splits = dlg.get_params()
        if not delimiter:
            return

        def _on_done(new_snap: TableSnapshot) -> None:
            self._model.apply_snapshot(new_snap)
            self._update_ui_state()
            self.statusBar().showMessage("Spalte erfolgreich aufgeteilt.", 5000)

        self._run_background_task(
            title="Text in Spalten",
            initial_message="Teile Spalte auf...",
            fn=lambda cancel, progress: self._engine.split_text_to_columns(
                col_id=col_id,
                delimiter=delimiter,
                max_splits=max_splits,
                cancel=cancel,
                progress=progress,
            ),
            on_finished=_on_done,
        )

    def open_mojibake_dialog(self, col_idx: int | None = None) -> None:
        """Analyze non-ASCII sample asynchronously and open the Anti-Mojibaker repair dialog."""
        snap = self._model.snapshot
        if snap is None or not snap.columns:
            return
        explicit_col = col_idx is not None
        if col_idx is None:
            cur = self._table_view.currentIndex()
            col_idx = cur.column() if cur.isValid() else 0
        if not (0 <= col_idx < len(snap.columns)):
            col_idx = 0

        def _on_samples_ready(samples: list[str]) -> None:
            cur_snap = self._model.snapshot
            if cur_snap is None or not cur_snap.columns:
                return
            dlg = MojibakeRepairDialog(
                engine=self._engine,
                columns=cur_snap.columns,
                initial_col_idx=col_idx,
                initial_samples=samples,
                parent=self,
                preselect_only_initial=explicit_col,
            )
            if dlg.exec() != MojibakeRepairDialog.DialogCode.Accepted:
                return
            cfg = dlg.get_config()
            if not cfg.col_ids:
                return

            def _on_repaired(new_snap: TableSnapshot) -> None:
                self._model.apply_snapshot(new_snap)
                self._update_ui_state()
                self.statusBar().showMessage(new_snap.description, 5000)

            self._run_background_task(
                title="Encoding / Mojibake reparieren",
                initial_message=f"Repariere {len(cfg.col_ids)} Spalte(n)...",
                fn=lambda cancel, progress: self._engine.apply_mojibake_repair(
                    cfg,
                    progress_cb=progress,
                    cancel_token=cancel,
                ),
                on_finished=_on_repaired,
            )

        sample_col_ids = (
            [snap.columns[col_idx].col_id]
            if explicit_col
            else [c.col_id for c in snap.columns]
        )
        self._run_background_task(
            title="Mojibake-Analyse",
            initial_message="Sammle Nicht-ASCII-Stichprobe...",
            fn=lambda cancel, _progress: self._engine.sample_non_ascii_values_multi(
                sample_col_ids,
                max_samples=200,
                max_scan_batches=20,
                cancel_token=cancel,
            ),
            on_finished=_on_samples_ready,
        )

    # ------------------------------------------------------------------
    # Phase 17: Column Data Type Conversion Dialog (Text <-> Number)
    # ------------------------------------------------------------------

    def open_column_type_dialog(self, col_idx: int | None = None) -> None:
        """Open the post-import column type conversion dialog (`Text` <-> `Number`)."""
        snap = self._model.snapshot
        if snap is None or not snap.columns:
            return

        initial_col_ids: list[str] = []
        if col_idx is not None and 0 <= col_idx < len(snap.columns):
            initial_col_ids = [snap.columns[col_idx].col_id]
        else:
            sel_model = self._table_view.selectionModel()
            if sel_model is not None:
                seen: set[int] = set()
                for sel_range in sel_model.selection():
                    for c_i in range(sel_range.left(), sel_range.right() + 1):
                        if 0 <= c_i < len(snap.columns) and c_i not in seen:
                            seen.add(c_i)
                            initial_col_ids.append(snap.columns[c_i].col_id)
            if not initial_col_ids:
                cur_idx = self._table_view.currentIndex()
                if cur_idx.isValid() and 0 <= cur_idx.column() < len(snap.columns):
                    initial_col_ids = [snap.columns[cur_idx.column()].col_id]

        dlg = ColumnTypeDialog(
            engine=self._engine,
            columns=snap.columns,
            initial_col_ids=initial_col_ids,
            parent=self,
        )
        if dlg.exec() != ColumnTypeDialog.DialogCode.Accepted:
            return

        cfg = dlg.get_config()
        if not cfg.col_ids:
            return

        def _on_converted(new_snap: TableSnapshot) -> None:
            self._model.apply_snapshot(new_snap)
            self._update_ui_state()
            self.statusBar().showMessage(new_snap.description, 5000)

        self._run_background_task(
            title="Spaltentyp ändern",
            initial_message=f"Konvertiere {len(cfg.col_ids)} Spalte(n)...",
            fn=lambda cancel, progress: self._engine.convert_column_type(
                cfg,
                progress_cb=progress,
                cancel_token=cancel,
            ),
            on_finished=_on_converted,
        )

    # ------------------------------------------------------------------
    # Phase 15: Date Format Conversion Dialog (Ctrl+1)
    # ------------------------------------------------------------------

    def open_date_format_dialog(self, col_idx: int | None = None) -> None:
        """Open the LibreOffice Calc-style date format conversion dialog."""
        snap = self._model.snapshot
        if snap is None or not snap.columns:
            return

        initial_col_ids: list[str] = []
        if col_idx is not None and 0 <= col_idx < len(snap.columns):
            initial_col_ids = [snap.columns[col_idx].col_id]
        else:
            sel_model = self._table_view.selectionModel()
            if sel_model is not None:
                seen: set[int] = set()
                for sel_range in sel_model.selection():
                    for c_i in range(sel_range.left(), sel_range.right() + 1):
                        if 0 <= c_i < len(snap.columns) and c_i not in seen:
                            seen.add(c_i)
                            initial_col_ids.append(snap.columns[c_i].col_id)
            if not initial_col_ids:
                cur_idx = self._table_view.currentIndex()
                if cur_idx.isValid() and 0 <= cur_idx.column() < len(snap.columns):
                    initial_col_ids = [snap.columns[cur_idx.column()].col_id]

        dlg = DateFormatDialog(
            engine=self._engine,
            columns=snap.columns,
            initial_col_ids=initial_col_ids,
            parent=self,
        )
        if dlg.exec() != DateFormatDialog.DialogCode.Accepted:
            return

        cfg = dlg.get_config()
        if not cfg.col_ids:
            return

        def _on_converted(new_snap: TableSnapshot) -> None:
            self._model.apply_snapshot(new_snap)
            self._update_ui_state()
            self.statusBar().showMessage(new_snap.description, 5000)

        self._run_background_task(
            title="Datumsformat umstellen",
            initial_message=f"Konvertiere {len(cfg.col_ids)} Spalte(n)...",
            fn=lambda cancel, progress: self._engine.convert_date_format(
                cfg,
                progress_cb=progress,
                cancel_token=cancel,
            ),
            on_finished=_on_converted,
        )

    # ------------------------------------------------------------------
    # Phase 6: Formula Bar & Python/Polars Calculated Column Dialog
    # ------------------------------------------------------------------

    def _on_current_cell_changed(self, row: int, col: int) -> None:
        snap = self._model.snapshot
        if (
            snap is None
            or not (0 <= col < self._model.columnCount())
            or not (0 <= row < self._model.rowCount())
        ):
            self._formula_bar.set_cell_context(-1, -1, "")
            return
        if self._model.is_phantom_cell(row, col):
            self._formula_bar.set_cell_context(row, col, "")
            return
        idx = self._model.index(row, col)
        val = self._model.data(idx, Qt.ItemDataRole.EditRole)
        self._formula_bar.set_cell_context(row, col, "" if val is None else str(val))

    def _on_formula_bar_commit(self, mode: str, text: str) -> None:
        snap = self._model.snapshot
        if snap is None:
            return
        if mode == "py":
            self.open_python_calc_dialog(initial_mode="python", initial_expr=text)
            return
        cur = self._table_view.currentIndex()
        if not cur.isValid():
            return
        self._model.setData(cur, text, Qt.ItemDataRole.EditRole)
        self._on_current_cell_changed(cur.row(), cur.column())

    def open_python_calc_dialog(
        self,
        _checked: bool = False,
        initial_mode: ExpressionMode = "polars",
        initial_expr: str = "",
    ) -> None:
        snap = self._model.snapshot
        if snap is None or not snap.columns:
            return
        dlg = PythonCalcDialog(
            engine=self._engine,
            columns=snap.columns,
            has_active_filters=bool(snap.active_filters),
            initial_mode=initial_mode,
            initial_expr=initial_expr,
            parent=self,
        )
        if dlg.exec() != PythonCalcDialog.DialogCode.Accepted:
            return

        target_name, overwrite_id, expr_text, mode, only_vis = dlg.get_params()

        def _on_done(new_snap: TableSnapshot) -> None:
            self._model.apply_snapshot(new_snap)
            self._update_ui_state()
            self.statusBar().showMessage(f"Spalte '{target_name}' berechnet.", 5000)

        self._run_background_task(
            title=f"Spalte berechnen: {target_name}",
            initial_message=f"Berechne '{target_name}'...",
            fn=lambda cancel, progress: self._engine.apply_expression_column(
                target_col_name=target_name,
                overwrite_col_id=overwrite_id,
                expr_text=expr_text,
                mode=mode,
                only_visible=only_vis,
                cancel=cancel,
                progress=progress,
            ),
            on_finished=_on_done,
        )

    def open_recipe_panel(self, initial_recipe: Recipe | None = None) -> None:
        """Open the Recipe & Automation dialog (1-click templates & Polars script export)."""
        recipe = initial_recipe if initial_recipe is not None else self._engine.get_active_recipe()
        dlg = RecipePanelDialog(recipe=recipe, parent=self)
        dlg.run_recipe_requested.connect(self.execute_recipe_async)
        dlg.exec()

    def run_template_file_dialog(self) -> None:
        """Pick a `.csvrecipe.json` template, input CSV, and output CSV and execute async."""
        tpl_name, _ = QFileDialog.getOpenFileName(
            self,
            "1-Klick-Vorlage auswählen",
            str(Path.home()),
            "CSV-Rezept-Vorlagen (*.csvrecipe.json *.json);;Alle Dateien (*.*)",
        )
        if not tpl_name:
            return
        try:
            recipe = Recipe.load(Path(tpl_name))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Ungültige Vorlage", f"Fehler beim Laden:\n{exc}")
            return

        in_name, _ = QFileDialog.getOpenFileName(
            self,
            f"Eingabe-CSV für '{recipe.name}' wählen",
            str(self._current_file.parent) if self._current_file else str(Path.home()),
            "CSV-Dateien (*.csv *.tsv *.txt);;Alle Dateien (*.*)",
        )
        if not in_name:
            return
        in_path = Path(in_name)
        default_out = in_path.with_name(f"{in_path.stem}_processed.csv")
        out_name, _ = QFileDialog.getSaveFileName(
            self,
            "Ausgabe-CSV wählen",
            str(default_out),
            "CSV-Dateien (*.csv);;Alle Dateien (*.*)",
        )
        if not out_name:
            return
        self.execute_recipe_async(recipe, in_path, Path(out_name))

    def execute_recipe_async(
        self,
        recipe: Recipe,
        input_path: Path,
        output_path: Path,
    ) -> None:
        """Run a `Recipe` on `input_path` -> `output_path` in the background worker pool."""

        def _on_done(out_p: Path) -> None:
            self.statusBar().showMessage(f"Vorlage abgeschlossen → {out_p.name}", 6000)
            QMessageBox.information(
                self,
                "Vorlage abgeschlossen",
                f"Rezept '{recipe.name}' erfolgreich ausgeführt.\n\nAusgabe:\n{out_p}",
            )

        self._run_background_task(
            title=f"Vorlage ausführen: {recipe.name}",
            initial_message=f"Verarbeite {input_path.name}...",
            fn=lambda cancel, progress: RecipeRunner.run(
                recipe=recipe,
                input_path=input_path,
                output_path=output_path,
                progress_cb=progress,
                cancel_token=cancel,
            ),
            on_finished=_on_done,
        )

    def perform_undo(self) -> None:
        if not self._engine.can_undo():
            return
        snap = self._engine.undo()
        self._model.apply_snapshot(snap)
        self._update_ui_state()

    def perform_redo(self) -> None:
        if not self._engine.can_redo():
            return
        snap = self._engine.redo()
        self._model.apply_snapshot(snap)
        self._update_ui_state()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile():
                    suffix = Path(url.toLocalFile()).suffix.lower()
                    if suffix in (".csv", ".tsv", ".txt", ".json"):
                        event.acceptProposedAction()
                        return
        event.ignore()

    def _load_and_open_recipe_file(self, path: Path) -> None:
        try:
            recipe = Recipe.load(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(
                self,
                "Ungültige Rezept-Datei",
                f"Die Datei '{path.name}' konnte nicht als Rezept geladen werden:\n{exc}",
            )
            return
        self.open_recipe_panel(recipe)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile():
                    path = Path(url.toLocalFile())
                    if path.is_file() and path.suffix.lower() == ".json":
                        event.acceptProposedAction()
                        QTimer.singleShot(
                            0, lambda p=path: self._load_and_open_recipe_file(p)
                        )
                        return
                    if path.is_file() and path.suffix.lower() in (".csv", ".tsv", ".txt"):
                        event.acceptProposedAction()
                        QTimer.singleShot(0, lambda p=path: self.open_csv_with_wizard(p))
                        return
        event.ignore()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._confirm_unsaved_on_close and not self._force_closing and self.is_dirty:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Ungespeicherte Änderungen")
            box.setText(
                "Das aktuelle Dokument enthält ungespeicherte Änderungen.\n"
                "Möchten Sie vor dem Beenden speichern?"
            )
            btn_save = box.addButton("Speichern", QMessageBox.ButtonRole.AcceptRole)
            btn_discard = box.addButton("Verwerfen", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = box.addButton("Abbrechen", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_save)
            box.exec()
            clicked = box.clickedButton()
            if clicked is btn_cancel or clicked not in (btn_save, btn_discard):
                event.ignore()
                return
            if clicked is btn_save:
                event.ignore()
                self.save_current_file(close_after_save=True)
                return

        self._ram_timer.stop()
        self._stats_timer.stop()
        if self._stats_cancel is not None:
            self._stats_cancel.cancel()
        if self._find_dialog is not None:
            self._find_dialog.close()
        for worker, _dialog in list(self._active_tasks):
            worker.cancel_token.cancel()
        QThreadPool.globalInstance().waitForDone(2000)
        self._lock_manager.release()
        self._engine.close()
        super().closeEvent(event)


_FAULT_LOG_HANDLE: TextIO | None = None


def get_crash_log_path() -> Path:
    """Return the path to the persistent crash log file."""
    return Path(tempfile.gettempdir()) / "csv_editor_crash.log"


def install_exception_hook() -> None:
    """Install a global `sys.excepthook` + `faulthandler` writing to a persistent crash log."""
    global _FAULT_LOG_HANDLE
    log_path = get_crash_log_path()
    try:
        if _FAULT_LOG_HANDLE is None or _FAULT_LOG_HANDLE.closed:
            _FAULT_LOG_HANDLE = open(log_path, "a", encoding="utf-8")
        faulthandler.enable(file=_FAULT_LOG_HANDLE, all_threads=True)
    except OSError:
        pass

    def _excepthook(
        exc_type: type[BaseException], exc_value: BaseException, exc_tb: Any
    ) -> None:
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        print(tb_text, file=sys.stderr)
        try:
            ts = datetime.datetime.now().isoformat(timespec="seconds")
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n=== Crash {ts} (PID {os.getpid()}) ===\n{tb_text}\n")
        except OSError:
            pass
        if QApplication.instance() is not None:
            QMessageBox.critical(
                None,
                "Unerwarteter Fehler",
                f"{exc_value}\n\nCrash-Log: {log_path}\n\n{tb_text[:1000]}",
            )

    sys.excepthook = _excepthook


def run_app(initial_file: Path | None = None) -> int:
    """Create the QApplication, install exception hook, and launch `MainWindow`."""
    app = QApplication.instance()
    created_app = False
    if app is None:
        app = QApplication(sys.argv)
        app.setApplicationName("CSV Editor")
        app.setStyle("Fusion")
        created_app = True

    install_exception_hook()

    window = MainWindow()
    window.show()

    if initial_file is not None and initial_file.exists():
        QTimer.singleShot(0, lambda: window.open_csv_with_wizard(initial_file))

    if created_app:
        return int(app.exec())
    return 0
