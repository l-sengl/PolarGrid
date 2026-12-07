"""LibreOffice-inspired CSV Import Wizard with live 100-row preview."""

from __future__ import annotations

from pathlib import Path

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
        self._selected_col_idx: int = 0
        self._last_headers: list[str] = []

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

        self.selected_col_label = QLabel("Spaltentyp (Spalte A):", self)
        preview_header_row.addWidget(self.selected_col_label)

        self.column_type_combo = QComboBox(self)
        for label, value in IMPORT_COLUMN_TYPE_OPTIONS:
            self.column_type_combo.addItem(label, value)
        self.column_type_combo.setToolTip(
            "Klicken Sie auf einen Spaltenkopf in der Vorschau und wählen Sie den Spaltentyp "
            "(wie in LibreOffice Calc)."
        )
        preview_header_row.addWidget(self.column_type_combo)

        preview_header_row.addWidget(QLabel("Datumsziel:", self))
        self.date_target_format_combo = QComboBox(self)
        for label, fmt in _IMPORT_DATE_TARGET_FORMATS:
            self.date_target_format_combo.addItem(label, fmt)
        preview_header_row.addWidget(self.date_target_format_combo)

        root.addLayout(preview_header_row)

        self.preview_table = QTableWidget(self)
        self.preview_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preview_table.setAlternatingRowColors(True)
        self.preview_table.setWordWrap(False)
        vheader = self.preview_table.verticalHeader()
        vheader.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        vheader.setDefaultSectionSize(22)
        self.preview_table.horizontalHeader().sectionClicked.connect(self._on_preview_col_selected)
        self.preview_table.currentCellChanged.connect(
            lambda _r, c, _pr, _pc: self._on_preview_col_selected(c) if c >= 0 else None
        )
        root.addWidget(self.preview_table, 1)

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
        self.all_as_text_check.toggled.connect(self._on_option_changed)
        self.column_type_combo.currentIndexChanged.connect(self._on_column_type_changed)
        self.date_target_format_combo.currentIndexChanged.connect(self._on_option_changed)

    def _on_preview_col_selected(self, col_idx: int) -> None:
        if col_idx < 0 or col_idx >= len(self._last_headers):
            return
        self._selected_col_idx = col_idx
        col_name = self._last_headers[col_idx]
        self.selected_col_label.setText(
            f"Spaltentyp ({excel_col_name(col_idx)}: {col_name}):"
        )
        self._updating_controls = True
        try:
            cur_type = self._column_types.get(col_idx, "auto")
            idx = self.column_type_combo.findData(cur_type)
            if idx >= 0:
                self.column_type_combo.setCurrentIndex(idx)
        finally:
            self._updating_controls = False

    def _on_column_type_changed(self) -> None:
        if self._updating_controls:
            return
        col_type: ImportColumnType = self.column_type_combo.currentData() or "auto"
        if col_type == "auto":
            self._column_types.pop(self._selected_col_idx, None)
        else:
            self._column_types[self._selected_col_idx] = col_type
        self.refresh_preview()

    def set_column_type(self, col_idx: int, col_type: ImportColumnType) -> None:
        """Programmatically set a column's import type and refresh the preview."""
        if col_type == "auto":
            self._column_types.pop(col_idx, None)
        else:
            self._column_types[col_idx] = col_type
        if col_idx == self._selected_col_idx:
            self._updating_controls = True
            try:
                idx = self.column_type_combo.findData(col_type)
                if idx >= 0:
                    self.column_type_combo.setCurrentIndex(idx)
            finally:
                self._updating_controls = False
        self.refresh_preview()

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

        return CsvImportConfig(
            path=self._file_path,
            encoding=encoding,
            delimiter=delimiter,
            quote_char=quote_char,
            line_terminator=line_terminator,
            has_header=self.has_header_check.isChecked(),
            skip_rows=self.skip_rows_spin.value(),
            all_as_text=self.all_as_text_check.isChecked(),
            column_types=dict(self._column_types),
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
        self._last_headers = list(headers)
        self.preview_table.clear()
        self.preview_table.setColumnCount(len(headers))
        self.preview_table.setRowCount(len(rows))
        self.preview_table.setHorizontalHeaderLabels(
            [
                f"{excel_col_name(i)}: {name}"
                f"{_COL_TYPE_BADGE.get(self._column_types.get(i, 'auto'), '')}"
                for i, name in enumerate(headers)
            ]
        )
        for r_idx, row in enumerate(rows):
            for c_idx, cell in enumerate(row):
                self.preview_table.setItem(r_idx, c_idx, QTableWidgetItem(cell))

        if headers:
            clamped = min(self._selected_col_idx, len(headers) - 1)
            self._on_preview_col_selected(clamped)
