"""LibreOffice-inspired CSV Import Wizard with live 100-row preview."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.dates import IMPORT_COLUMN_TYPE_OPTIONS
from csv_editor.engine.types import (
    CsvImportConfig,
    ImportColumnType,
    LineTerminatorOption,
    SniffResult,
    excel_col_name,
)

_COMMON_ENCODINGS: tuple[str, ...] = (
    "utf-8",
    "utf-8-sig",
    "cp1252",
    "iso-8859-1",
    "iso-8859-15",
    "utf-16-le",
    "utf-16-be",
    "latin-1",
)

_DELIMITER_PRESETS: tuple[tuple[str, str], ...] = (
    ("Semikolon (;)", ";"),
    ("Komma (,)", ","),
    ("Tabulator (\\t)", "\t"),
    ("Pipe (|)", "|"),
    ("Andere:", "__custom__"),
)

_QUOTE_OPTIONS: tuple[tuple[str, str | None], ...] = (
    ('Doppelte Anführungszeichen (")', '"'),
    ("Einfache Anführungszeichen (')", "'"),
    ("Keins (deaktiviert)", None),
)

_EOL_OPTIONS: tuple[tuple[str, LineTerminatorOption], ...] = (
    ("Auto", "auto"),
    ("CRLF (\\r\\n)", "\r\n"),
    ("LF (\\n)", "\n"),
    ("CR (\\r)", "\r"),
)

_IMPORT_DATE_TARGET_FORMATS: tuple[tuple[str, str], ...] = (
    ("ISO (JJJJ-MM-TT)", "YYYY-MM-DD"),
    ("Deutsch (TT.MM.JJJJ)", "TT.MM.JJJJ"),
    ("US (MM/TT/JJJJ)", "MM/TT/JJJJ"),
    ("ISO Zeitstempel (JJJJ-MM-TT HH:MM:SS)", "JJJJ-MM-TT HH:MM:SS"),
    ("Deutsch Zeitstempel (TT.MM.JJJJ HH:MM:SS)", "TT.MM.JJJJ HH:MM:SS"),
)

_COL_TYPE_BADGE: dict[ImportColumnType, str] = {
    "auto": "",
    "text": " [Text]",
    "number": " [Zahl]",
    "integer": " [Ganzzahl]",
    "float": " [Dezimal]",
    "date_dmy": " [TMJ]",
    "date_mdy": " [MTJ]",
    "date_ymd": " [JMT]",
}


class ImportWizardDialog(QDialog):
    """LibreOffice-style CSV import configuration dialog with instant preview."""

    def __init__(
        self,
        engine: CsvEngine,
        file_path: Path,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._file_path = Path(file_path)
        self._updating_controls = False
        self._column_types: dict[int, ImportColumnType] = {}
        self._last_headers: list[str] = []
        self.column_type_combos: list[QComboBox] = []

        self.setWindowTitle(f"CSV-Import-Assistent — {self._file_path.name}")
        self.resize(900, 620)

        self._build_ui()

        # Run initial auto-detection
        initial = self._engine.sniff(self._file_path)
        self._apply_sniff_result(initial, populate_controls=True)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        header_info = QLabel(f"<b>Datei:</b> {self._file_path}", self)
        header_info.setWordWrap(True)
        root.addWidget(header_info)

        # Options container (two columns side by side)
        options_row = QHBoxLayout()

        left_group = QGroupBox("Format && Kodierung", self)
        left_form = QFormLayout(left_group)

        self.encoding_combo = QComboBox(self)
        self.encoding_combo.setEditable(True)
        self.encoding_combo.addItems(_COMMON_ENCODINGS)
        left_form.addRow("Zeichensatz (Encoding):", self.encoding_combo)

        delim_row = QHBoxLayout()
        self.delimiter_combo = QComboBox(self)
        for label, value in _DELIMITER_PRESETS:
            self.delimiter_combo.addItem(label, value)
        self.custom_delimiter_edit = QLineEdit(self)
        self.custom_delimiter_edit.setMaxLength(1)
        self.custom_delimiter_edit.setFixedWidth(48)
        self.custom_delimiter_edit.setPlaceholderText(";")
        self.custom_delimiter_edit.setEnabled(False)
        delim_row.addWidget(self.delimiter_combo, 1)
        delim_row.addWidget(self.custom_delimiter_edit)
        left_form.addRow("Trennzeichen:", delim_row)

        self.quote_combo = QComboBox(self)
        for label, value in _QUOTE_OPTIONS:
            self.quote_combo.addItem(label, value)
        left_form.addRow("Texttrenner (Quote):", self.quote_combo)

        eol_row = QHBoxLayout()
        self.eol_combo = QComboBox(self)
        for label, value in _EOL_OPTIONS:
            self.eol_combo.addItem(label, value)
        self.detected_eol_label = QLabel("", self)
        eol_row.addWidget(self.eol_combo, 1)
        eol_row.addWidget(self.detected_eol_label)
        left_form.addRow("Zeilenende:", eol_row)

        options_row.addWidget(left_group, 1)

        right_group = QGroupBox("Zeilen && Datentypen", self)
        right_form = QFormLayout(right_group)

        self.skip_rows_spin = QSpinBox(self)
        self.skip_rows_spin.setRange(0, 1_000_000)
        self.skip_rows_spin.setValue(0)
        right_form.addRow("Zeilen überspringen:", self.skip_rows_spin)

        self.has_header_check = QCheckBox("Erste Zeile als Spaltenköpfe verwenden", self)
        self.has_header_check.setChecked(True)
        right_form.addRow("", self.has_header_check)

        self.all_as_text_check = QCheckBox(
            "Alles als Text laden (erhält führende Nullen)", self
        )
        self.all_as_text_check.setChecked(True)
        right_form.addRow("", self.all_as_text_check)

        options_row.addWidget(right_group, 1)
        root.addLayout(options_row)

        self.warning_label = QLabel("", self)
        self.warning_label.setStyleSheet(
            "QLabel { color: #8a4b00; background: #fff3cd; padding: 6px; border-radius: 4px; }"
        )
        self.warning_label.setVisible(False)
        root.addWidget(self.warning_label)

        preview_header_row = QHBoxLayout()
        preview_label = QLabel("<b>Vorschau (erste 100 Zeilen):</b>", self)
        preview_header_row.addWidget(preview_label)
        preview_header_row.addStretch(1)

        preview_header_row.addWidget(QLabel("Datumsziel:", self))
        self.date_target_format_combo = QComboBox(self)
        for label, fmt in _IMPORT_DATE_TARGET_FORMATS:
            self.date_target_format_combo.addItem(label, fmt)
        preview_header_row.addWidget(self.date_target_format_combo)

        root.addLayout(preview_header_row)

        # Coupled container: synced per-column type dropdown bar directly above preview table
        self.preview_container = QWidget(self)
        preview_container_layout = QVBoxLayout(self.preview_container)
        preview_container_layout.setContentsMargins(0, 0, 0, 0)
        preview_container_layout.setSpacing(0)

        bar_height = max(28, self.date_target_format_combo.sizeHint().height() + 4)
        self.column_type_bar = QWidget(self.preview_container)
        self.column_type_bar.setFixedHeight(bar_height)

        self._type_corner_label = QLabel("Typ:", self.column_type_bar)
        self._type_corner_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self._type_clip_widget = QWidget(self.column_type_bar)

        preview_container_layout.addWidget(self.column_type_bar)

        self.preview_table = QTableWidget(self.preview_container)
        self.preview_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preview_table.setAlternatingRowColors(True)
        self.preview_table.setWordWrap(False)
        vheader = self.preview_table.verticalHeader()
        vheader.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        vheader.setDefaultSectionSize(22)
        hheader = self.preview_table.horizontalHeader()
        hheader.setDefaultSectionSize(135)
        hheader.setMinimumSectionSize(75)
        hheader.setStretchLastSection(False)
        preview_container_layout.addWidget(self.preview_table, 1)

        root.addWidget(self.preview_container, 1)

        # Keep per-column dropdowns pixel-aligned during scroll, column resize, and layout changes
        self.preview_table.horizontalScrollBar().valueChanged.connect(
            self._sync_column_dropdown_geometries
        )
        self.preview_table.horizontalScrollBar().rangeChanged.connect(
            self._sync_column_dropdown_geometries
        )
        hheader.sectionResized.connect(self._sync_column_dropdown_geometries)
        hheader.sectionMoved.connect(self._sync_column_dropdown_geometries)
        hheader.geometriesChanged.connect(self._sync_column_dropdown_geometries)
        vheader.geometriesChanged.connect(self._sync_column_dropdown_geometries)
        self.preview_table.installEventFilter(self)
        self.preview_table.viewport().installEventFilter(self)
        self.column_type_bar.installEventFilter(self)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("Importieren")
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setText("Abbrechen")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        # Wire live preview updates
        self.encoding_combo.currentTextChanged.connect(self._on_option_changed)
        self.delimiter_combo.currentIndexChanged.connect(self._on_delimiter_combo_changed)
        self.custom_delimiter_edit.textChanged.connect(self._on_option_changed)
        self.quote_combo.currentIndexChanged.connect(self._on_option_changed)
        self.eol_combo.currentIndexChanged.connect(self._on_option_changed)
        self.skip_rows_spin.valueChanged.connect(self._on_option_changed)
        self.has_header_check.toggled.connect(self._on_option_changed)
        self.all_as_text_check.toggled.connect(self._on_all_as_text_toggled)
        self.date_target_format_combo.currentIndexChanged.connect(self._on_option_changed)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._sync_column_dropdown_geometries)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched in (
            self.preview_table,
            self.preview_table.viewport(),
            self.column_type_bar,
        ) and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
            QEvent.Type.LayoutRequest,
        ):
            self._sync_column_dropdown_geometries()
            if event.type() == QEvent.Type.Show:
                QTimer.singleShot(0, self._sync_column_dropdown_geometries)
        return super().eventFilter(watched, event)

    def _effective_column_type(self, col_idx: int) -> ImportColumnType:
        if self.all_as_text_check.isChecked():
            return "text"
        return self._column_types.get(col_idx, "auto")

    def column_type_combo_for(self, col_idx: int) -> QComboBox:
        """Return the per-column type selector QComboBox for `col_idx`."""
        return self.column_type_combos[col_idx]

    def _rebuild_column_dropdowns(self, headers: list[str]) -> None:
        """Ensure exactly one synced QComboBox exists per preview column."""
        if len(headers) != len(self.column_type_combos):
            for old_combo in self.column_type_combos:
                old_combo.setParent(None)
                old_combo.deleteLater()
            self.column_type_combos.clear()

            for col_idx in range(len(headers)):
                combo = QComboBox(self._type_clip_widget)
                combo.setSizeAdjustPolicy(
                    QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
                )
                combo.setMinimumContentsLength(6)
                for label, value in IMPORT_COLUMN_TYPE_OPTIONS:
                    combo.addItem(label, value)
                combo.view().setMinimumWidth(220)
                combo.currentIndexChanged.connect(
                    lambda _idx, c=col_idx: self._on_column_dropdown_changed(c)
                )
                combo.show()
                self.column_type_combos.append(combo)

        for col_idx, (combo, name) in enumerate(
            zip(self.column_type_combos, headers, strict=True)
        ):
            combo.setToolTip(
                f"Spaltentyp für {excel_col_name(col_idx)}: {name}"
            )

        self._sync_column_dropdown_values()
        self._sync_column_dropdown_geometries()
        QTimer.singleShot(0, self._sync_column_dropdown_geometries)

    def _sync_column_dropdown_values(self) -> None:
        """Synchronize all per-column dropdown selections without firing change signals."""
        self._updating_controls = True
        try:
            for col_idx, combo in enumerate(self.column_type_combos):
                eff_type = self._effective_column_type(col_idx)
                idx = combo.findData(eff_type)
                if idx >= 0 and combo.currentIndex() != idx:
                    combo.setCurrentIndex(idx)
        finally:
            self._updating_controls = False

    def _sync_column_dropdown_geometries(self, *_args: object) -> None:
        """Align every per-column QComboBox with its preview_table column header."""
        hheader = self.preview_table.horizontalHeader()
        vheader = self.preview_table.verticalHeader()
        vp = self.preview_table.viewport()

        vp_top_left = vp.mapTo(self.preview_container, QPoint(0, 0))
        left_x = vp_top_left.x()
        if left_x <= 0:
            left_x = self.preview_table.frameWidth() + (
                vheader.width() if vheader.isVisible() else 0
            )

        vp_width = vp.width()
        if vp_width <= 0:
            vp_width = max(0, self.column_type_bar.width() - left_x)

        bar_h = self.column_type_bar.height()
        self._type_corner_label.setGeometry(0, 0, max(0, left_x - 3), bar_h)
        self._type_clip_widget.setGeometry(left_x, 0, max(0, vp_width), bar_h)

        pad_y = 2
        combo_h = max(20, bar_h - 2 * pad_y)
        for col_idx, combo in enumerate(self.column_type_combos):
            sec_x = hheader.sectionViewportPosition(col_idx)
            sec_w = hheader.sectionSize(col_idx)
            combo.setGeometry(sec_x + 1, pad_y, max(0, sec_w - 2), combo_h)

    def _on_all_as_text_toggled(self, checked: bool) -> None:
        if self._updating_controls:
            return
        if checked:
            self._column_types.clear()
        else:
            # Blanket Text columns switch back to Standard ("auto") when unchecked manually
            self._column_types = {
                k: v for k, v in self._column_types.items() if v != "text"
            }
        self._sync_column_dropdown_values()
        self.refresh_preview()

    def _on_column_dropdown_changed(self, col_idx: int) -> None:
        if self._updating_controls:
            return
        if col_idx < 0 or col_idx >= len(self.column_type_combos):
            return
        col_type: ImportColumnType = self.column_type_combos[col_idx].currentData() or "auto"
        self._apply_column_type_change(col_idx, col_type)

    def _apply_column_type_change(self, col_idx: int, col_type: ImportColumnType) -> None:
        if col_idx < 0:
            return
        num_cols = len(self._last_headers)

        if self.all_as_text_check.isChecked():
            if col_type == "text":
                self._sync_column_dropdown_values()
                return
            # Diverging one column from global "all_as_text": uncheck the global box
            # while explicitly preserving all other columns as "text".
            self._column_types = {i: "text" for i in range(num_cols) if i != col_idx}
            if col_type != "auto":
                self._column_types[col_idx] = col_type
            self._updating_controls = True
            try:
                self.all_as_text_check.setChecked(False)
            finally:
                self._updating_controls = False
        else:
            if col_type == "auto":
                self._column_types.pop(col_idx, None)
            else:
                self._column_types[col_idx] = col_type

            # Reverse feedback: if every visible column is now "text", re-check all_as_text
            if num_cols > 0 and all(
                self._column_types.get(i, "auto") == "text" for i in range(num_cols)
            ):
                self._column_types.clear()
                self._updating_controls = True
                try:
                    self.all_as_text_check.setChecked(True)
                finally:
                    self._updating_controls = False

        self._sync_column_dropdown_values()
        self.refresh_preview()

    def set_column_type(self, col_idx: int, col_type: ImportColumnType) -> None:
        """Programmatically set a column's import type and refresh the preview."""
        self._apply_column_type_change(col_idx, col_type)

    def _on_delimiter_combo_changed(self) -> None:
        is_custom = self.delimiter_combo.currentData() == "__custom__"
        self.custom_delimiter_edit.setEnabled(is_custom)
        if is_custom and not self.custom_delimiter_edit.text():
            self.custom_delimiter_edit.setFocus()
        self._on_option_changed()

    def _on_option_changed(self) -> None:
        if self._updating_controls:
            return
        self.refresh_preview()

    def get_config(self) -> CsvImportConfig:
        """Build the current `CsvImportConfig` from all dialog controls."""
        encoding = self.encoding_combo.currentText().strip() or "utf-8"

        delim_data = self.delimiter_combo.currentData()
        if delim_data == "__custom__":
            custom_text = self.custom_delimiter_edit.text()
            delimiter = custom_text[0] if custom_text else ";"
        else:
            delimiter = str(delim_data)

        quote_char: str | None = self.quote_combo.currentData()
        line_terminator: LineTerminatorOption = self.eol_combo.currentData()

        target_fmt = str(self.date_target_format_combo.currentData() or "YYYY-MM-DD")
        all_as_text = self.all_as_text_check.isChecked()
        if all_as_text:
            effective_col_types: dict[int, ImportColumnType] = {}
        elif self._last_headers:
            num_cols = len(self._last_headers)
            effective_col_types = {
                k: v for k, v in self._column_types.items() if 0 <= k < num_cols
            }
        else:
            effective_col_types = dict(self._column_types)

        return CsvImportConfig(
            path=self._file_path,
            encoding=encoding,
            delimiter=delimiter,
            quote_char=quote_char,
            line_terminator=line_terminator,
            has_header=self.has_header_check.isChecked(),
            skip_rows=self.skip_rows_spin.value(),
            all_as_text=all_as_text,
            column_types=effective_col_types,
            import_date_target_format=target_fmt,
        )

    def refresh_preview(self) -> None:
        """Re-sniff the 256 KB prefix with current overrides and update the preview table."""
        cfg = self.get_config()
        result = self._engine.sniff(self._file_path, override=cfg)
        self._apply_sniff_result(result, populate_controls=False)

    def _apply_sniff_result(self, result: SniffResult, populate_controls: bool) -> None:
        if populate_controls:
            self._updating_controls = True
            try:
                cfg = result.detected_config

                # Encoding
                enc_idx = self.encoding_combo.findText(cfg.encoding)
                if enc_idx >= 0:
                    self.encoding_combo.setCurrentIndex(enc_idx)
                else:
                    self.encoding_combo.setCurrentText(cfg.encoding)

                # Delimiter
                delim_idx = self.delimiter_combo.findData(cfg.delimiter)
                if delim_idx >= 0:
                    self.delimiter_combo.setCurrentIndex(delim_idx)
                    self.custom_delimiter_edit.setEnabled(False)
                else:
                    custom_idx = self.delimiter_combo.findData("__custom__")
                    self.delimiter_combo.setCurrentIndex(custom_idx)
                    self.custom_delimiter_edit.setEnabled(True)
                    self.custom_delimiter_edit.setText(cfg.delimiter)

                # Quote char
                q_idx = self.quote_combo.findData(cfg.quote_char)
                if q_idx >= 0:
                    self.quote_combo.setCurrentIndex(q_idx)

                # Line terminator
                eol_idx = self.eol_combo.findData(cfg.line_terminator)
                if eol_idx >= 0:
                    self.eol_combo.setCurrentIndex(eol_idx)

                self.skip_rows_spin.setValue(cfg.skip_rows)
                self.has_header_check.setChecked(cfg.has_header)
                self.all_as_text_check.setChecked(cfg.all_as_text)
                if cfg.all_as_text:
                    self._column_types.clear()
                else:
                    self._column_types = dict(cfg.column_types)
            finally:
                self._updating_controls = False

        self.detected_eol_label.setText(f"({result.detected_eol_display})")

        if result.had_encoding_replacements:
            self.warning_label.setText(
                "Hinweis: Ungültige Byte-Sequenzen wurden mit dem gewählten Zeichensatz als "
                "'\ufffd' (U+FFFD) ersetzt. Prüfen Sie ggf. ein anderes Encoding (z. B. cp1252)."
            )
            self.warning_label.setVisible(True)
        else:
            self.warning_label.setVisible(False)

        headers = result.preview_headers
        rows = result.preview_rows
        col_count_changed = len(headers) != self.preview_table.columnCount()
        self._last_headers = list(headers)

        if col_count_changed:
            self.preview_table.clear()
            self.preview_table.setColumnCount(len(headers))
        else:
            self.preview_table.clearContents()

        self.preview_table.setRowCount(len(rows))
        self.preview_table.setHorizontalHeaderLabels(
            [
                f"{excel_col_name(i)}: {name}"
                f"{_COL_TYPE_BADGE.get(self._effective_column_type(i), '')}"
                for i, name in enumerate(headers)
            ]
        )
        for r_idx, row in enumerate(rows):
            for c_idx, cell in enumerate(row):
                self.preview_table.setItem(r_idx, c_idx, QTableWidgetItem(cell))

        self._rebuild_column_dropdowns(headers)
