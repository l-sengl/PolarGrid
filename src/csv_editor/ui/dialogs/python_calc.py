"""Calculated Column & Python/Polars Transformation dialog (Ctrl+E) with 20-row live preview."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.types import ColumnRef, ExpressionMode, excel_col_name

PREVIEW_ROWS: int = 20


class PythonCalcDialog(QDialog):
    """Dialog for Calc / Polars / Python column expressions with live 20-row Before -> After."""

    def __init__(
        self,
        engine: CsvEngine,
        columns: Sequence[ColumnRef],
        has_active_filters: bool = False,
        initial_mode: ExpressionMode = "polars",
        initial_expr: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._columns = list(columns)
        self._preview_valid = False

        self.setWindowTitle("Berechnete Spalte & Python-Transformation")
        self.setMinimumWidth(680)
        self.setMinimumHeight(520)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        # --- Mode & Expression ---
        form = QFormLayout()
        self.mode_combo = QComboBox(self)
        self.mode_combo.addItem("Polars-Ausdruck (schnell, z.B. c(\"Preis\") * 1.19)", "polars")
        self.mode_combo.addItem("Calc-Formel (z.B. =WENN(B1>100; RUNDEN(B1*1.19; 2); 0))", "calc")
        self.mode_combo.addItem("Python-Ausdruck (z.B. val.strip()[:5] oder row['Name'])", "python")
        for idx in range(self.mode_combo.count()):
            if self.mode_combo.itemData(idx) == initial_mode:
                self.mode_combo.setCurrentIndex(idx)
                break
        self.mode_combo.currentIndexChanged.connect(self._schedule_preview)

        self.expr_edit = QLineEdit(self)
        self.expr_edit.setText(initial_expr)
        self.expr_edit.setPlaceholderText('z.B. c("Preis") * 1.19  oder  =A1 & "-" & B1')
        self.expr_edit.textChanged.connect(self._schedule_preview)

        form.addRow("Modus:", self.mode_combo)
        form.addRow("Ausdruck:", self.expr_edit)
        root.addLayout(form)

        # --- Target column choice ---
        target_row = QHBoxLayout()
        self.new_col_radio = QRadioButton("Neue Spalte:", self)
        self.new_col_radio.setChecked(True)
        self.new_col_name_edit = QLineEdit(self)
        self.new_col_name_edit.setText(f"Berechnet_{len(self._columns) + 1}")

        self.overwrite_radio = QRadioButton("Spalte überschreiben:", self)
        self.overwrite_combo = QComboBox(self)
        for idx, col in enumerate(self._columns):
            self.overwrite_combo.addItem(f"{excel_col_name(idx)}: {col.name}", col.col_id)
        self.overwrite_combo.setEnabled(False)
        self.overwrite_combo.currentIndexChanged.connect(self._schedule_preview)

        self.new_col_radio.toggled.connect(self._on_target_toggled)
        target_row.addWidget(self.new_col_radio)
        target_row.addWidget(self.new_col_name_edit, 1)
        target_row.addWidget(self.overwrite_radio)
        target_row.addWidget(self.overwrite_combo, 1)
        root.addLayout(target_row)

        self.only_visible_check = QCheckBox(
            "Nur auf aktuell sichtbare (gefilterte) Zeilen anwenden", self
        )
        self.only_visible_check.setEnabled(has_active_filters)
        self.only_visible_check.setChecked(False)
        root.addWidget(self.only_visible_check)

        # --- Status / Error feedback ---
        self.error_label = QLabel("", self)
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(
            "color: #FFFFFF; background-color: #B71C1C; padding: 4px 6px; "
            "border-radius: 3px; font-weight: bold;"
        )
        root.addWidget(self.error_label)

        # --- 20-row live preview table ---
        root.addWidget(
            QLabel(f"Live-Vorschau (erste {PREVIEW_ROWS} Zeilen: Vorher → Nachher):", self)
        )
        self.preview_table = QTableWidget(self)
        self.preview_table.setColumnCount(2)
        self.preview_table.setHorizontalHeaderLabels(["Vorher", "Nachher"])
        self.preview_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.preview_table.verticalHeader().setDefaultSectionSize(22)
        self.preview_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        root.addWidget(self.preview_table, 1)

        # --- Buttons ---
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton("Abbrechen", self)
        cancel_btn.clicked.connect(self.reject)
        self.apply_btn = QPushButton("Auf Tabelle anwenden", self)
        self.apply_btn.setDefault(True)
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(self.apply_btn)
        root.addLayout(btn_row)

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(120)
        self._preview_timer.timeout.connect(self.refresh_preview)

        if initial_expr:
            self.refresh_preview()

    def _on_target_toggled(self, new_checked: bool) -> None:
        self.new_col_name_edit.setEnabled(new_checked)
        self.overwrite_combo.setEnabled(not new_checked)
        self._schedule_preview()

    def _schedule_preview(self, *_args: object) -> None:
        self._preview_timer.start()

    def refresh_preview(self) -> None:
        """Evaluate the current expression on the first 20 rows and update the preview table."""
        expr = self.expr_edit.text().strip()
        if not expr:
            self.error_label.setText("")
            self.preview_table.setRowCount(0)
            self._preview_valid = False
            self.apply_btn.setEnabled(False)
            return

        mode: ExpressionMode = self.mode_combo.currentData()
        src_col_id = (
            str(self.overwrite_combo.currentData())
            if self.overwrite_radio.isChecked() and self.overwrite_combo.count() > 0
            else None
        )

        try:
            pairs = self._engine.preview_expression(
                expr_text=expr,
                mode=mode,
                source_col_id=src_col_id,
                sample_rows=PREVIEW_ROWS,
            )
        except Exception as exc:  # noqa: BLE001
            self.error_label.setText(f"Fehler im Ausdruck: {exc}")
            self.preview_table.setRowCount(0)
            self._preview_valid = False
            self.apply_btn.setEnabled(False)
            return

        self.error_label.setText("")
        self.preview_table.setRowCount(len(pairs))
        for r_idx, (before, after) in enumerate(pairs):
            b_str = "" if before is None else str(before)
            a_str = "" if after is None else str(after)
            self.preview_table.setItem(r_idx, 0, QTableWidgetItem(b_str))
            self.preview_table.setItem(r_idx, 1, QTableWidgetItem(a_str))

        self._preview_valid = True
        self.apply_btn.setEnabled(True)

    def get_params(self) -> tuple[str, str | None, str, ExpressionMode, bool]:
        """Return `(target_col_name, overwrite_col_id, expr_text, mode, only_visible)`."""
        mode: ExpressionMode = self.mode_combo.currentData()
        expr = self.expr_edit.text().strip()
        only_vis = self.only_visible_check.isChecked()
        if self.overwrite_radio.isChecked() and self.overwrite_combo.count() > 0:
            ov_id = str(self.overwrite_combo.currentData())
            ov_name = next((c.name for c in self._columns if c.col_id == ov_id), "")
            return ov_name, ov_id, expr, mode, only_vis
        name = self.new_col_name_edit.text().strip() or f"Berechnet_{len(self._columns) + 1}"
        return name, None, expr, mode, only_vis
