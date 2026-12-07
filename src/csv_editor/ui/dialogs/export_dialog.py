"""CSV Export configuration dialog."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from csv_editor.engine.types import ConcreteLineTerminator, CsvExportConfig

_EXPORT_ENCODINGS: tuple[str, ...] = (
    "utf-8",
    "utf-8-sig",
    "cp1252",
    "iso-8859-1",
    "utf-16",
)

_DELIMITER_PRESETS: tuple[tuple[str, str], ...] = (
    ("Semikolon (;)", ";"),
    ("Komma (,)", ","),
    ("Tabulator (\\t)", "\t"),
    ("Pipe (|)", "|"),
    ("Andere:", "__custom__"),
)

_QUOTE_OPTIONS: tuple[tuple[str, str], ...] = (
    ('Doppelte Anführungszeichen (")', '"'),
    ("Einfache Anführungszeichen (')", "'"),
    ("Keins", ""),
)

_EOL_OPTIONS: tuple[tuple[str, ConcreteLineTerminator], ...] = (
    ("CRLF (\\r\\n) — Windows / Excel", "\r\n"),
    ("LF (\\n) — Linux / macOS", "\n"),
    ("CR (\\r) — Classic Mac", "\r"),
)


class ExportDialog(QDialog):
    """Dialog for configuring streaming CSV export parameters."""

    def __init__(
        self,
        default_path: Path | None = None,
        has_active_filters: bool = False,
        parent: QWidget | None = None,
        initial_config: CsvExportConfig | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Als CSV exportieren")
        self.setMinimumWidth(520)

        root = QVBoxLayout(self)
        form = QFormLayout()

        # Target path
        path_row = QHBoxLayout()
        self.path_edit = QLineEdit(self)
        if default_path is not None:
            self.path_edit.setText(str(default_path))
        self.browse_button = QPushButton("Durchsuchen...", self)
        self.browse_button.clicked.connect(self._browse_target)
        path_row.addWidget(self.path_edit, 1)
        path_row.addWidget(self.browse_button)
        form.addRow("Zieldatei:", path_row)

        # Encoding
        self.encoding_combo = QComboBox(self)
        self.encoding_combo.setEditable(True)
        self.encoding_combo.addItems(_EXPORT_ENCODINGS)
        form.addRow("Zeichensatz (Encoding):", self.encoding_combo)

        # Delimiter
        delim_row = QHBoxLayout()
        self.delimiter_combo = QComboBox(self)
        for label, value in _DELIMITER_PRESETS:
            self.delimiter_combo.addItem(label, value)
        self.custom_delimiter_edit = QLineEdit(self)
        self.custom_delimiter_edit.setMaxLength(1)
        self.custom_delimiter_edit.setFixedWidth(48)
        self.custom_delimiter_edit.setEnabled(False)
        self.delimiter_combo.currentIndexChanged.connect(self._on_delim_changed)
        delim_row.addWidget(self.delimiter_combo, 1)
        delim_row.addWidget(self.custom_delimiter_edit)
        form.addRow("Trennzeichen:", delim_row)

        # Quote char
        self.quote_combo = QComboBox(self)
        for label, value in _QUOTE_OPTIONS:
            self.quote_combo.addItem(label, value)
        form.addRow("Texttrenner (Quote):", self.quote_combo)

        # Line terminator
        self.eol_combo = QComboBox(self)
        for label, value in _EOL_OPTIONS:
            self.eol_combo.addItem(label, value)
        form.addRow("Zeilenende:", self.eol_combo)

        # Header & visible-only checkboxes
        self.include_header_check = QCheckBox("Spaltenköpfe einschließen", self)
        self.include_header_check.setChecked(True)
        form.addRow("", self.include_header_check)

        self.only_visible_check = QCheckBox(
            "Nur sichtbare (gefilterte) Zeilen exportieren", self
        )
        self.only_visible_check.setChecked(False)
        form.addRow("", self.only_visible_check)

        root.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("Exportieren")
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setText("Abbrechen")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        if initial_config is not None:
            self._apply_initial_config(initial_config)

    def _apply_initial_config(self, cfg: CsvExportConfig) -> None:
        enc_idx = self.encoding_combo.findText(cfg.encoding)
        if enc_idx >= 0:
            self.encoding_combo.setCurrentIndex(enc_idx)
        elif cfg.encoding:
            self.encoding_combo.setCurrentText(cfg.encoding)

        delim_idx = self.delimiter_combo.findData(cfg.delimiter)
        if delim_idx >= 0:
            self.delimiter_combo.setCurrentIndex(delim_idx)
            self.custom_delimiter_edit.setEnabled(False)
        elif cfg.delimiter:
            custom_idx = self.delimiter_combo.findData("__custom__")
            if custom_idx >= 0:
                self.delimiter_combo.setCurrentIndex(custom_idx)
            self.custom_delimiter_edit.setEnabled(True)
            self.custom_delimiter_edit.setText(cfg.delimiter[:1])

        q_val = cfg.quote_char or ""
        q_idx = self.quote_combo.findData(q_val)
        if q_idx >= 0:
            self.quote_combo.setCurrentIndex(q_idx)

        eol_idx = self.eol_combo.findData(cfg.line_terminator)
        if eol_idx >= 0:
            self.eol_combo.setCurrentIndex(eol_idx)

        self.include_header_check.setChecked(cfg.include_header)

    def _on_delim_changed(self) -> None:
        is_custom = self.delimiter_combo.currentData() == "__custom__"
        self.custom_delimiter_edit.setEnabled(is_custom)
        if is_custom:
            self.custom_delimiter_edit.setFocus()

    def _browse_target(self) -> None:
        start_dir = self.path_edit.text().strip() or str(Path.home())
        filename, _ = QFileDialog.getSaveFileName(
            self,
            "CSV-Datei speichern unter",
            start_dir,
            "CSV-Dateien (*.csv);;Textdateien (*.txt);;Alle Dateien (*)",
        )
        if filename:
            self.path_edit.setText(filename)

    def _validate_and_accept(self) -> None:
        if not self.path_edit.text().strip():
            QMessageBox.warning(self, "Zieldatei fehlt", "Bitte wählen Sie eine Zieldatei aus.")
            return
        if (
            self.delimiter_combo.currentData() == "__custom__"
            and len(self.custom_delimiter_edit.text()) != 1
        ):
            QMessageBox.warning(
                self,
                "Ungültiges Trennzeichen",
                "Bitte geben Sie genau ein Zeichen als benutzerdefiniertes Trennzeichen ein.",
            )
            return
        self.accept()

    def only_visible(self) -> bool:
        return self.only_visible_check.isChecked()

    def get_config(self) -> CsvExportConfig:
        delim_data = self.delimiter_combo.currentData()
        if delim_data == "__custom__":
            delimiter = self.custom_delimiter_edit.text() or ";"
        else:
            delimiter = str(delim_data)

        encoding = self.encoding_combo.currentText().strip() or "utf-8"
        quote_char = str(self.quote_combo.currentData())
        line_terminator: ConcreteLineTerminator = self.eol_combo.currentData()

        return CsvExportConfig(
            path=Path(self.path_edit.text().strip()),
            encoding=encoding,
            delimiter=delimiter,
            quote_char=quote_char,
            line_terminator=line_terminator,
            include_header=self.include_header_check.isChecked(),
        )
