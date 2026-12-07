"""Text-to-Columns assistant dialog with instant 20-row live preview."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.types import ColumnRef, excel_col_name

_DELIMITER_PRESETS: list[tuple[str, str | None]] = [
    ("Komma (,)", ","),
    ("Semikolon (;)", ";"),
    ("Tabulator (\\t)", "\t"),
    ("Bindestrich (-)", "-"),
    ("Leerzeichen ( )", " "),
    ("Pipe (|)", "|"),
    ("Benutzerdefiniert...", None),
]

PREVIEW_ROW_LIMIT: int = 20


class TextToColumnsDialog(QDialog):
    """Dialog to split one column by a delimiter with a 20-row live preview table."""

    def __init__(
        self,
        engine: CsvEngine,
        columns: Sequence[ColumnRef],
        initial_col_idx: int = 0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._columns = list(columns)
        self._sample_cache: dict[str, list[str]] = {}

        self.setWindowTitle("Text in Spalten")
        self.setMinimumWidth(620)
        self.setMinimumHeight(460)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        form = QFormLayout()

        self.col_combo = QComboBox(self)
        for idx, col in enumerate(self._columns):
            self.col_combo.addItem(f"{excel_col_name(idx)}: {col.name}", col.col_id)
        if 0 <= initial_col_idx < len(self._columns):
            self.col_combo.setCurrentIndex(initial_col_idx)
        self.col_combo.currentIndexChanged.connect(self._refresh_preview)

        delim_row = QHBoxLayout()
        self.delim_combo = QComboBox(self)
        for label, delim in _DELIMITER_PRESETS:
            self.delim_combo.addItem(label, delim)
        self.delim_combo.currentIndexChanged.connect(self._on_delim_preset_changed)

        self.custom_delim_edit = QLineEdit(self)
        self.custom_delim_edit.setPlaceholderText("Trennzeichen...")
        self.custom_delim_edit.setVisible(False)
        self.custom_delim_edit.textChanged.connect(self._refresh_preview)

        delim_row.addWidget(self.delim_combo, 1)
        delim_row.addWidget(self.custom_delim_edit, 1)

        self.max_splits_spin = QSpinBox(self)
        self.max_splits_spin.setRange(0, 255)
        self.max_splits_spin.setValue(0)
        self.max_splits_spin.setSpecialValueText("Automatisch (alle Teile)")
        self.max_splits_spin.valueChanged.connect(self._refresh_preview)

        form.addRow("Quellspalte:", self.col_combo)
        form.addRow("Trennzeichen:", delim_row)
        form.addRow("Max. Trennungen:", self.max_splits_spin)
        root.addLayout(form)

        root.addWidget(QLabel(f"Live-Vorschau (erste {PREVIEW_ROW_LIMIT} Zeilen):", self))

        self.preview_table = QTableWidget(self)
        self.preview_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.preview_table.verticalHeader().setDefaultSectionSize(22)
        self.preview_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        root.addWidget(self.preview_table, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton("Abbrechen", self)
        cancel_btn.clicked.connect(self.reject)
        self.apply_btn = QPushButton("Aufteilen", self)
        self.apply_btn.setDefault(True)
        self.apply_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(self.apply_btn)
        root.addLayout(btn_row)

        self._refresh_preview()

    def _on_delim_preset_changed(self) -> None:
        is_custom = self.delim_combo.currentData() is None
        self.custom_delim_edit.setVisible(is_custom)
        if is_custom:
            self.custom_delim_edit.setFocus()
        self._refresh_preview()

    def _current_delimiter(self) -> str:
        preset = self.delim_combo.currentData()
        if preset is not None:
            return str(preset)
        return self.custom_delim_edit.text()

    def _get_sample_values(self, col_id: str) -> list[str]:
        cached = self._sample_cache.get(col_id)
        if cached is not None:
            return cached
        page = self._engine.fetch_page(0, PREVIEW_ROW_LIMIT, col_ids=[col_id])
        raw = page.get(col_id, [])
        vals = ["" if v is None else (v if isinstance(v, str) else str(v)) for v in raw]
        self._sample_cache[col_id] = vals
        return vals

    def _refresh_preview(self) -> None:
        col_id = self.col_combo.currentData()
        delim = self._current_delimiter()
        self.apply_btn.setEnabled(bool(col_id) and bool(delim))

        if not col_id or not delim:
            self.preview_table.setRowCount(0)
            self.preview_table.setColumnCount(0)
            return

        samples = self._get_sample_values(str(col_id))
        max_splits = self.max_splits_spin.value()

        split_rows: list[list[str]] = []
        max_cols = 1
        for txt in samples:
            parts = txt.split(delim, max_splits) if max_splits > 0 else txt.split(delim)
            split_rows.append(parts)
            if len(parts) > max_cols:
                max_cols = len(parts)

        if max_splits > 0:
            max_cols = max_splits + 1

        src_name = next((c.name for c in self._columns if c.col_id == col_id), "Spalte")
        headers = [f"{src_name}_{i + 1}" for i in range(max_cols)]

        self.preview_table.setRowCount(len(split_rows))
        self.preview_table.setColumnCount(max_cols)
        self.preview_table.setHorizontalHeaderLabels(headers)
        for r_idx, parts in enumerate(split_rows):
            for c_idx in range(max_cols):
                val = parts[c_idx] if c_idx < len(parts) else ""
                self.preview_table.setItem(r_idx, c_idx, QTableWidgetItem(val))

    def get_params(self) -> tuple[str, str, int]:
        """Return `(col_id, delimiter, max_splits)`."""
        return (
            str(self.col_combo.currentData()),
            self._current_delimiter(),
            self.max_splits_spin.value(),
        )
