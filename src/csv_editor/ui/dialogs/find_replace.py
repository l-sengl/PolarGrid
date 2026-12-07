"""Non-modal Find & Replace dialog (Ctrl+F / Ctrl+H) with Regex and column scope."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from csv_editor.engine.types import ColumnRef, excel_col_name


class FindReplaceDialog(QDialog):
    """Non-modal Find & Replace dialog emitting signals to the host window."""

    # (query, col_ids_or_none, regex, case_sensitive)
    find_next_requested = Signal(str, object, bool, bool)
    # (query, replacement, col_ids_or_none, regex, case_sensitive)
    replace_all_requested = Signal(str, str, object, bool, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Suchen & Ersetzen")
        self.setModal(False)
        self.setMinimumWidth(440)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        form = QFormLayout()
        self.find_edit = QLineEdit(self)
        self.find_edit.setPlaceholderText("Suchbegriff oder Regex...")
        self.find_edit.returnPressed.connect(self._emit_find_next)

        self.replace_edit = QLineEdit(self)
        self.replace_edit.setPlaceholderText("Ersetzen durch...")

        self.scope_combo = QComboBox(self)
        self.scope_combo.addItem("Alle Spalten", None)

        form.addRow("Suchen nach:", self.find_edit)
        form.addRow("Ersetzen durch:", self.replace_edit)
        form.addRow("Bereich:", self.scope_combo)
        root.addLayout(form)

        opts_row = QHBoxLayout()
        self.case_check = QCheckBox("Groß-/Kleinschreibung", self)
        self.regex_check = QCheckBox("Regulärer Ausdruck (Regex)", self)
        opts_row.addWidget(self.case_check)
        opts_row.addWidget(self.regex_check)
        opts_row.addStretch(1)
        root.addLayout(opts_row)

        self.status_label = QLabel("", self)
        root.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        self.find_next_btn = QPushButton("Weitersuchen", self)
        self.find_next_btn.setDefault(True)
        self.find_next_btn.clicked.connect(self._emit_find_next)

        self.replace_all_btn = QPushButton("Alle ersetzen", self)
        self.replace_all_btn.clicked.connect(self._emit_replace_all)

        close_btn = QPushButton("Schließen", self)
        close_btn.clicked.connect(self.close)

        btn_row.addWidget(self.find_next_btn)
        btn_row.addWidget(self.replace_all_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

    def set_columns(self, columns: Sequence[ColumnRef]) -> None:
        """Refresh the column scope dropdown while preserving the current selection if possible."""
        prev_data = self.scope_combo.currentData()
        self.scope_combo.clear()
        self.scope_combo.addItem("Alle Spalten", None)
        restore_idx = 0
        for idx, col in enumerate(columns):
            self.scope_combo.addItem(f"{excel_col_name(idx)}: {col.name}", col.col_id)
            if col.col_id == prev_data:
                restore_idx = idx + 1
        self.scope_combo.setCurrentIndex(restore_idx)

    def focus_find(self) -> None:
        self.find_edit.setFocus()
        self.find_edit.selectAll()

    def focus_replace(self) -> None:
        self.replace_edit.setFocus()
        self.replace_edit.selectAll()

    def set_status(self, message: str) -> None:
        self.status_label.setText(message)

    def _selected_col_ids(self) -> list[str] | None:
        cid = self.scope_combo.currentData()
        return [str(cid)] if cid is not None else None

    def _emit_find_next(self) -> None:
        query = self.find_edit.text()
        if not query:
            self.set_status("Bitte Suchbegriff eingeben.")
            return
        self.find_next_requested.emit(
            query,
            self._selected_col_ids(),
            self.regex_check.isChecked(),
            self.case_check.isChecked(),
        )

    def _emit_replace_all(self) -> None:
        query = self.find_edit.text()
        if not query:
            self.set_status("Bitte Suchbegriff eingeben.")
            return
        self.replace_all_requested.emit(
            query,
            self.replace_edit.text(),
            self._selected_col_ids(),
            self.regex_check.isChecked(),
            self.case_check.isChecked(),
        )
